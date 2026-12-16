from __future__ import annotations

import concurrent.futures
from difflib import SequenceMatcher
import json
import os
import re
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd


STREAMLIT_APP_MODULE = "streamlit_app"


def _running_as_streamlit_entrypoint() -> bool:
    if __name__ != "__main__":
        return False
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
    except Exception:
        return False
    return get_script_run_ctx() is not None


if _running_as_streamlit_entrypoint():
    os.environ.setdefault("JR_SKIP_WARM_CACHE", "1")
    from streamlit_app import main as streamlit_main
    import streamlit as st

    streamlit_main()
    st.stop()


DB_TABLES = {
    "combustivel": "dashboard_combustivel",
    "combustivel_km": "dashboard_combustivel_km",
    "empilhadeira_horas": "dashboard_empilhadeira_horas",
    "combustiveis": "dashboard_combustiveis",
    "postos": "dashboard_postos",
    "manutencao": "dashboard_manutencao",
    "pneus": "dashboard_pneus",
    "hoteis": "dashboard_hoteis",
    "pedagio": "dashboard_pedagio",
    "aluguel_veiculos": "dashboard_aluguel_veiculos",
    "peso": "dashboard_peso",
    "rodagem_rota": "dashboard_rodagem_rota",
    "rotas": "dashboard_rotas",
    "rota_entregas": "dashboard_rota_entregas",
    "velocidade": "dashboard_velocidade",
    "placas": "dashboard_placas",
    "salarios_transporte": "dashboard_salarios_transporte",
    "diarias_equipe": "dashboard_diarias_equipe",
    "alertas_vex": "dashboard_alertas_vex",
}
DB_METADATA_TABLE = "dashboard_metadata"
BACKEND_BUILD_VERSION = "aluguel-multiplicar-meses-v1"
ROUTES_BUILD_VERSION = "rotas-horas-operacao-unica-v32"
PEDAGIO_CHART_VERSION = "all-types-v1"
PEDAGIO_INSURANCE_PERIOD_VERSION = "annual-total-v3"
PEDAGIO_TRACKER_VERSION = "monthly-active-plates-v3"
PEDAGIO_IPVA_VERSION = "annual-append-v1"
IMPORT_PROGRESS_VERSION = "all-imports-v1"
FROTA_COST_VERSION = "stationary-fixed-cost-v2"
USE_LEGACY_ROUTE_HOTEL_ALLOCATION = False
BACKUP_METADATA_KEY = "backup.last_downloaded_at"
COLLABORATOR_ALIASES_METADATA_KEY = "routes.collaborator_aliases"
ROUTE_ALIASES_METADATA_KEY = "routes.route_aliases"
PEDAGIO_INSURANCE_TOTAL_MIGRATION_KEY = "pedagio.insurance_total_migration_v2"
ROUTE_STAFF_LOCAL_DAILY_RATE = 32.0
ROUTE_STAFF_OTHER_DAILY_RATE = 100.0
TRACKER_EXCLUDED_PLATES = {
    "QPT9H51",
    "RET0001",
    "RUV3J96",
    "SEM PLACA",
    "TQQ5C84",
    "PXN3I36",
    "PVY3H23",
    "LMY9I11",
    "HCH3D58",
    "FGE6C78",
}
_DB_ENGINE = None
# As versoes das tabelas invalidam os caches imediatamente nas escritas feitas
# por este processo. Para leituras, consultar o Neon a cada poucos segundos
# acrescentava latencia em praticamente toda interacao do Streamlit.
_METADATA_CACHE_SECONDS = float(os.environ.get("JR_METADATA_CACHE_SECONDS", "120") or 120)
_METADATA_CACHE = {"loaded": False, "loaded_at": 0.0, "values": {}, "lock": threading.Lock()}
_DATASET_SCHEMA_READY: set[str] = set()
_DATASET_SCHEMA_LOCK = threading.Lock()
_PEDAGIO_INSURANCE_MIGRATION_LOCK = threading.Lock()
_PEDAGIO_INSURANCE_MIGRATION_READY = False

ImportProgressCallback = Callable[[float, str], None]


def _report_import_progress(
    callback: ImportProgressCallback | None,
    current: int,
    total: int,
    stage: str,
    *,
    start: float = 0.0,
    end: float = 1.0,
) -> None:
    """Reporta progresso sem sobrecarregar a interface com uma atualizacao por linha."""
    if callback is None:
        return
    total = max(int(total), 1)
    current = min(max(int(current), 0), total)
    stride = max(total // 100, 1)
    if current not in {0, total} and current % stride:
        return
    fraction = start + ((end - start) * current / total)
    callback(min(max(float(fraction), 0.0), 1.0), stage)

_PEDAGIO_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_ALUGUEL_VEICULOS_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_COMBUSTIVEL_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_COMBUSTIVEL_KM_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_EMPILHADEIRA_HORAS_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_MANUTENCAO_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_PNEUS_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_HOTEIS_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_PESO_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_RODAGEM_ROTA_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_ROTAS_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_ROTA_ENTREGAS_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_VELOCIDADE_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_OVERVIEW_CACHE = {"mtimes": None, "dados": None}
_PLATE_REGISTRY_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_PLACAS_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_SALARIOS_TRANSPORTE_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_DIARIAS_EQUIPE_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_ALERTAS_VEX_CACHE = {"mtime": None, "df": None, "lock": threading.Lock()}
_TEXT_REGISTRY_CACHES = {
    "combustiveis": {"mtime": None, "df": None, "lock": threading.Lock()},
    "postos": {"mtime": None, "df": None, "lock": threading.Lock()},
}
_CACHE_MAP = {
    "combustivel": _COMBUSTIVEL_CACHE,
    "combustivel_km": _COMBUSTIVEL_KM_CACHE,
    "empilhadeira_horas": _EMPILHADEIRA_HORAS_CACHE,
    "manutencao": _MANUTENCAO_CACHE,
    "pneus": _PNEUS_CACHE,
    "hoteis": _HOTEIS_CACHE,
    "pedagio": _PEDAGIO_CACHE,
    "aluguel_veiculos": _ALUGUEL_VEICULOS_CACHE,
    "peso": _PESO_CACHE,
    "rodagem_rota": _RODAGEM_ROTA_CACHE,
    "rotas": _ROTAS_CACHE,
    "rota_entregas": _ROTA_ENTREGAS_CACHE,
    "velocidade": _VELOCIDADE_CACHE,
    "placas": _PLACAS_CACHE,
    "salarios_transporte": _SALARIOS_TRANSPORTE_CACHE,
    "diarias_equipe": _DIARIAS_EQUIPE_CACHE,
    "alertas_vex": _ALERTAS_VEX_CACHE,
}

_COMBUSTIVEL_COLUMNS = [
    "Data",
    "Mes",
    "Km Rodados",
    "Litros",
    "Custo",
    "Combustivel",
    "POSTOS",
    "PLACA",
    "Categoria",
]
_COMBUSTIVEL_KM_COLUMNS = ["Mes", "PLACA", "Km Rodados"]
_EMPILHADEIRA_HORAS_COLUMNS = ["Mes", "PLACA", "Horas"]
_COMBUSTIVEIS_COLUMNS = ["Combustivel"]
_POSTOS_COLUMNS = ["POSTOS"]
_MANUTENCAO_COLUMNS = ["Data", "Mes", "Custo", "PLACA", "OFICINA", "Categoria"]
_PNEUS_COLUMNS = ["Data", "Mes", "PLACA", "Categoria", "Fornecedor", "Quantidade", "Medida", "Custo", "Observacao"]
_HOTEIS_COLUMNS = [
    "Data",
    "Valor",
    "Dias",
    "Mes",
    "Motorista",
    "Ajudante",
    "Cidade",
    "Hotel",
    "Tipo",
    "Categoria",
    "Reserva ID",
    "Reserva Origem ID",
    "Nao Planejada",
    "Observacao",
    "Origem",
    "Atualizado Em",
]
_PEDAGIO_COLUMNS = ["PLACA", "Tipo", "Custo", "Valor Total", "Mes", "Data", "Inicio", "Fim", "Categoria"]
_ALUGUEL_VEICULOS_COLUMNS = [
    "Data",
    "Mes",
    "Inicio",
    "Fim",
    "PLACA",
    "Fornecedor",
    "Custo",
    "Observacao",
    "Categoria",
]
_PESO_COLUMNS = ["Data", "Mes", "Cidade", "Rota", "Peso", "Valor", "PLACA", "Categoria"]
_RODAGEM_ROTA_COLUMNS = ["Mes", "Rota", "PLACA", "Km Rodados"]
_ROTAS_COLUMNS = [
    "Rota ID",
    "Hash PDF",
    "Arquivo",
    "Data",
    "Mes",
    "Emissao",
    "Previsao",
    "Saida",
    "Retorno",
    "Jornadas",
    "Horas Operacao",
    "Codigo Rota",
    "Rota",
    "Carga",
    "PLACA",
    "Categoria",
    "Veiculo",
    "Motorista",
    "Ajudante",
    "Peso Carga",
    "Peso Manifesto",
    "Telefone",
    "Empresa",
    "KM Rodados",
    "Status",
    "Paginas",
    "Entregas",
    "Observacao",
    "Texto Extraido",
    "Importado Em",
    "Atualizado Em",
]
_ROTA_ENTREGAS_COLUMNS = [
    "Entrega ID",
    "Rota ID",
    "Carga",
    "Documento",
    "Cliente Codigo",
    "Cliente",
    "Pedido Filial",
    "Pedido",
    "Vendedor",
    "Ordem",
    "Carrinho",
    "Cidade",
    "Endereco",
    "Telefone",
    "Observacao",
    "Peso Pedido",
    "Valor Nota",
    "Forma Recebimento",
    "Valor Recebimento",
    "Corte",
    "Pagina",
    "Texto Extraido",
]
_VELOCIDADE_COLUMNS = [
    "Data",
    "Mes",
    "Identificador",
    "PLACA",
    "Categoria",
    "Motorista",
    "Rota",
    "Origem",
    "Destino",
    "Saida",
    "Chegada",
    "Distancia Km",
    "Velocidade Maxima",
    "Limite KmH",
    "Eventos Excesso",
    "Tempo Parado Min",
    "Meta Minutos",
    "Observacao",
]
_PLACAS_COLUMNS = ["PLACA", "Categoria", "Diaria"]
_SALARIOS_TRANSPORTE_COLUMNS = ["Mes", "Valor"]
_DIARIAS_EQUIPE_COLUMNS = [
    "Inicio", "Fim", "Mes", "Colaborador", "Funcao", "Valor",
    "Arquivo", "Hash Documento", "Importado Em",
]
_ALERTAS_VEX_COLUMNS = ["Data", "Mes", "PLACA", "Local", "IGN", "Categoria"]
_ALERTAS_VEX_SEED_PATH = Path(__file__).resolve().parent / "data" / "alertas_vex_base.csv"
_PLATE_ALIASES = {
    "EUX6525": "EUX6F25",
}
_DATASET_COLUMNS = {
    "combustivel": _COMBUSTIVEL_COLUMNS,
    "combustivel_km": _COMBUSTIVEL_KM_COLUMNS,
    "empilhadeira_horas": _EMPILHADEIRA_HORAS_COLUMNS,
    "combustiveis": _COMBUSTIVEIS_COLUMNS,
    "postos": _POSTOS_COLUMNS,
    "manutencao": _MANUTENCAO_COLUMNS,
    "pneus": _PNEUS_COLUMNS,
    "hoteis": _HOTEIS_COLUMNS,
    "pedagio": _PEDAGIO_COLUMNS,
    "aluguel_veiculos": _ALUGUEL_VEICULOS_COLUMNS,
    "peso": _PESO_COLUMNS,
    "rodagem_rota": _RODAGEM_ROTA_COLUMNS,
    "rotas": _ROTAS_COLUMNS,
    "rota_entregas": _ROTA_ENTREGAS_COLUMNS,
    "velocidade": _VELOCIDADE_COLUMNS,
    "placas": _PLACAS_COLUMNS,
    "salarios_transporte": _SALARIOS_TRANSPORTE_COLUMNS,
    "diarias_equipe": _DIARIAS_EQUIPE_COLUMNS,
    "alertas_vex": _ALERTAS_VEX_COLUMNS,
}
_COLUMN_SQL_TYPES = {
    "Data": "TIMESTAMP",
    "Inicio": "TIMESTAMP",
    "Fim": "TIMESTAMP",
    "Saida": "TIMESTAMP",
    "Retorno": "TIMESTAMP",
    "Emissao": "TIMESTAMP",
    "Previsao": "TIMESTAMP",
    "Importado Em": "TIMESTAMPTZ",
    "Chegada": "TIMESTAMP",
    "Mes": "TEXT",
    "Km Rodados": "DOUBLE PRECISION",
    "KM Rodados": "DOUBLE PRECISION",
    "Peso Carga": "DOUBLE PRECISION",
    "Peso Manifesto": "DOUBLE PRECISION",
    "Peso Pedido": "DOUBLE PRECISION",
    "Valor Nota": "DOUBLE PRECISION",
    "Valor Recebimento": "DOUBLE PRECISION",
    "Paginas": "DOUBLE PRECISION",
    "Entregas": "DOUBLE PRECISION",
    "Ordem": "DOUBLE PRECISION",
    "Pagina": "DOUBLE PRECISION",
    "Corte": "BOOLEAN",
    "Horas": "DOUBLE PRECISION",
    "Horas Operacao": "DOUBLE PRECISION",
    "Litros": "DOUBLE PRECISION",
    "Custo": "DOUBLE PRECISION",
    "Valor Total": "DOUBLE PRECISION",
    "Combustivel": "TEXT",
    "POSTOS": "TEXT",
    "PLACA": "TEXT",
    "Categoria": "TEXT",
    "Reserva ID": "UUID",
    "Reserva Origem ID": "BIGINT",
    "Nao Planejada": "BOOLEAN",
    "Atualizado Em": "TIMESTAMPTZ",
    "Diaria": "DOUBLE PRECISION",
    "Valor": "DOUBLE PRECISION",
    "Dias": "DOUBLE PRECISION",
    "Motorista": "TEXT",
    "Ajudante": "TEXT",
    "Cidade": "TEXT",
    "Rota": "TEXT",
    "Hotel": "TEXT",
    "Tipo": "TEXT",
    "OFICINA": "TEXT",
    "Peso": "DOUBLE PRECISION",
    "Distancia Km": "DOUBLE PRECISION",
    "Velocidade Maxima": "DOUBLE PRECISION",
    "Limite KmH": "DOUBLE PRECISION",
    "Eventos Excesso": "DOUBLE PRECISION",
    "Tempo Parado Min": "DOUBLE PRECISION",
    "Meta Minutos": "DOUBLE PRECISION",
    "Fornecedor": "TEXT",
    "Quantidade": "DOUBLE PRECISION",
    "Medida": "TEXT",
    "Identificador": "TEXT",
    "Origem": "TEXT",
    "Destino": "TEXT",
    "Observacao": "TEXT",
    "Local": "TEXT",
    "IGN": "TEXT",
}


def _database_url() -> str | None:
    for key in ("DATABASE_URL", "NEON_DATABASE_URL"):
        value = os.environ.get(key)
        if value:
            return value.strip()
    try:
        import streamlit as st

        for key in ("DATABASE_URL", "NEON_DATABASE_URL"):
            value = st.secrets.get(key)
            if value:
                return str(value).strip()
    except Exception:
        pass
    return None


def _normalize_database_url(url: str) -> str:
    if url.startswith("postgresql+"):
        return url
    if url.startswith("postgresql://"):
        return f"postgresql+psycopg://{url[len('postgresql://'):]}"
    if url.startswith("postgres://"):
        return f"postgresql+psycopg://{url[len('postgres://'):]}"
    return url


def _db_engine():
    global _DB_ENGINE
    url = _database_url()
    if not url:
        raise RuntimeError("DATABASE_URL/NEON_DATABASE_URL não configurada. Configure o Secret do Neon no Streamlit.")
    if _DB_ENGINE is None:
        from sqlalchemy import create_engine

        _DB_ENGINE = create_engine(_normalize_database_url(url), pool_pre_ping=True)
    return _DB_ENGINE


def _metadata_table_values(*, force: bool = False) -> dict:
    now = time.monotonic()
    with _METADATA_CACHE["lock"]:
        loaded = bool(_METADATA_CACHE["loaded"])
        loaded_at = float(_METADATA_CACHE["loaded_at"] or 0.0)
        if loaded and not force and now - loaded_at < _METADATA_CACHE_SECONDS:
            return dict(_METADATA_CACHE["values"])

    try:
        from sqlalchemy import text

        query = text(f'SELECT "key", value_json FROM "{DB_METADATA_TABLE}"')
        rows = pd.read_sql_query(query, _db_engine())
    except Exception:
        with _METADATA_CACHE["lock"]:
            if _METADATA_CACHE["loaded"]:
                return dict(_METADATA_CACHE["values"])
            _METADATA_CACHE["loaded"] = True
            _METADATA_CACHE["loaded_at"] = time.monotonic()
            _METADATA_CACHE["values"] = {}
        return {}

    values = {}
    for _, row in rows.iterrows():
        key = str(row.get("key") or "").strip()
        if not key:
            continue
        try:
            values[key] = json.loads(row.get("value_json"))
        except Exception:
            continue

    with _METADATA_CACHE["lock"]:
        _METADATA_CACHE["loaded"] = True
        _METADATA_CACHE["loaded_at"] = time.monotonic()
        _METADATA_CACHE["values"] = values
    return dict(values)


def _update_metadata_cache(key: str, value) -> None:
    with _METADATA_CACHE["lock"]:
        if not _METADATA_CACHE["loaded"]:
            return
        _METADATA_CACHE["values"][key] = value
        _METADATA_CACHE["loaded_at"] = time.monotonic()


def _db_metadata(key: str, default=None):
    return _metadata_table_values().get(key, default)


def _collaborator_name_key(value: object) -> str:
    try:
        if pd.isna(value):
            value = ""
    except (TypeError, ValueError):
        pass
    plain = unicodedata.normalize("NFKD", str(value or ""))
    plain = "".join(character for character in plain if not unicodedata.combining(character))
    return re.sub(r"\s+", " ", plain).strip().casefold()


def _collaborator_aliases() -> dict[str, str]:
    raw = _db_metadata(COLLABORATOR_ALIASES_METADATA_KEY, {})
    if not isinstance(raw, dict):
        return {}
    return {
        _collaborator_name_key(alias): re.sub(r"\s+", " ", str(canonical or "")).strip().upper()
        for alias, canonical in raw.items()
        if _collaborator_name_key(alias) and str(canonical or "").strip()
    }


def _canonical_collaborator_name(value: object, aliases: dict[str, str] | None = None) -> str:
    try:
        if pd.isna(value):
            value = ""
    except (TypeError, ValueError):
        pass
    name = re.sub(r"\s+", " ", str(value or "")).strip().upper()
    if not name:
        return ""
    alias_map = _collaborator_aliases() if aliases is None else aliases
    visited: set[str] = set()
    while True:
        key = _collaborator_name_key(name)
        if not key or key in visited or key not in alias_map:
            return name
        visited.add(key)
        replacement = re.sub(r"\s+", " ", str(alias_map[key] or "")).strip().upper()
        if not replacement:
            return name
        name = replacement


def _route_name_key(value: object) -> str:
    try:
        if pd.isna(value):
            value = ""
    except (TypeError, ValueError):
        pass
    plain = unicodedata.normalize("NFKD", str(value or ""))
    plain = "".join(character for character in plain if not unicodedata.combining(character))
    return re.sub(r"\s+", " ", plain).strip().casefold()


def _route_staff_daily_rate(
    route_name: object,
    *,
    local_rate: float = ROUTE_STAFF_LOCAL_DAILY_RATE,
    other_rate: float = ROUTE_STAFF_OTHER_DAILY_RATE,
) -> float:
    """Diária individual de motorista/ajudante conforme a cidade contida na rota."""
    normalized = _route_name_key(route_name).upper()
    is_divinopolis = "DIVINOPOL" in normalized
    is_carmo_do_cajuru = "CARMO" in normalized and "CAJURU" in normalized
    return max(float(local_rate if (is_divinopolis or is_carmo_do_cajuru) else other_rate), 0.0)


def _route_aliases() -> dict[str, str]:
    raw = _db_metadata(ROUTE_ALIASES_METADATA_KEY, {})
    if not isinstance(raw, dict):
        return {}
    return {
        _route_name_key(alias): re.sub(r"\s+", " ", str(canonical or "")).strip().upper()
        for alias, canonical in raw.items()
        if _route_name_key(alias) and str(canonical or "").strip()
    }


def _canonical_route_name(value: object, aliases: dict[str, str] | None = None) -> str:
    try:
        if pd.isna(value):
            value = ""
    except (TypeError, ValueError):
        pass
    name = re.sub(r"\s+", " ", str(value or "")).strip().upper()
    if not name:
        return ""
    alias_map = _route_aliases() if aliases is None else aliases
    visited: set[str] = set()
    while True:
        key = _route_name_key(name)
        if not key or key in visited or key not in alias_map:
            return name
        visited.add(key)
        replacement = re.sub(r"\s+", " ", str(alias_map[key] or "")).strip().upper()
        if not replacement:
            return name
        name = replacement


def _db_version(dataset: str):
    metadata = _metadata_table_values()
    return metadata.get(f"{dataset}.version", metadata.get("import.version", "database"))


def dashboard_data_version(
    datasets: list[str] | tuple[str, ...] | None = None,
    *,
    force: bool = False,
) -> tuple[tuple[str, str], ...]:
    metadata = _metadata_table_values(force=force)
    selected = tuple(datasets or DB_TABLES.keys())
    fallback = metadata.get("import.version", "database")
    return tuple(
        (dataset, str(metadata.get(f"{dataset}.version", fallback)))
        for dataset in selected
    )


def get_backup_status() -> dict:
    raw_value = _db_metadata(BACKUP_METADATA_KEY)
    downloaded_at = None
    if raw_value:
        try:
            downloaded_at = datetime.fromisoformat(str(raw_value).replace("Z", "+00:00"))
        except Exception:
            downloaded_at = None
    return {"last_downloaded_at": raw_value, "last_downloaded_datetime": downloaded_at}


def mark_backup_downloaded() -> str:
    timestamp = datetime.now(timezone.utc).isoformat()
    engine = _db_engine()
    with engine.begin() as conn:
        _write_metadata(conn, BACKUP_METADATA_KEY, timestamp)
    return timestamp


def _empty(columns: list[str]) -> pd.DataFrame:
    return pd.DataFrame(columns=columns)


def _ensure_dataset_table_for_read(engine, dataset: str) -> None:
    """Valida o schema uma vez por processo, nao a cada recarga do cache."""
    if dataset in _DATASET_SCHEMA_READY:
        return
    with _DATASET_SCHEMA_LOCK:
        if dataset in _DATASET_SCHEMA_READY:
            return
        with engine.begin() as conn:
            _ensure_dataset_table(conn, dataset)
        _DATASET_SCHEMA_READY.add(dataset)


def _read_database_table(dataset: str, columns: list[str], *, date_columns: list[str] | None = None) -> pd.DataFrame:
    table = DB_TABLES[dataset]
    try:
        from sqlalchemy import text

        engine = _db_engine()
        query = text(f'SELECT * FROM "{table}"')
        try:
            # O caminho normal deve ser somente leitura. Executar CREATE/ALTER
            # para cada tabela no primeiro acesso gerava dezenas de viagens ao
            # Neon e deixava a Visao geral parada antes de mostrar os KPIs.
            df = pd.read_sql_query(query, engine)
        except Exception:
            # Mantem a recuperacao automatica para banco novo ou incompleto,
            # mas so paga o custo de preparar o schema quando a leitura falha.
            _ensure_dataset_table_for_read(engine, dataset)
            df = pd.read_sql_query(query, engine)
    except Exception as exc:
        raise RuntimeError(f'Não foi possível ler a tabela "{table}" no Neon.') from exc

    for column in columns:
        if column not in df.columns:
            df[column] = pd.NA
    if date_columns:
        for column in date_columns:
            if column in df.columns:
                df[column] = pd.to_datetime(df[column], errors="coerce")

    df = df[columns + [column for column in df.columns if column not in columns]]
    df.attrs["anos_sheets"] = _db_metadata(f"{dataset}.anos_sheets", [])
    return df.copy()


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _bind_columns(columns: list[str], row: dict, prefix: str) -> tuple[dict[str, str], dict[str, object]]:
    refs: dict[str, str] = {}
    params: dict[str, object] = {}
    for index, column in enumerate(columns):
        bind_name = f"{prefix}_{index}"
        refs[column] = f":{bind_name}"
        params[bind_name] = row.get(column)
    return refs, params


def _metadata_value(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _write_metadata(conn, key: str, value) -> None:
    from sqlalchemy import text

    conn.execute(
        text(
            f"""
            CREATE TABLE IF NOT EXISTS {_quote_identifier(DB_METADATA_TABLE)} (
                "key" TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    conn.execute(
        text(
            f"""
            INSERT INTO {_quote_identifier(DB_METADATA_TABLE)} ("key", value_json, updated_at)
            VALUES (:key, :value_json, CURRENT_TIMESTAMP)
            ON CONFLICT (key)
            DO UPDATE SET value_json = EXCLUDED.value_json, updated_at = CURRENT_TIMESTAMP
            """
        ),
        {"key": key, "value_json": _metadata_value(value)},
    )
    _update_metadata_cache(key, value)


def _clear_dataset_cache(dataset: str) -> None:
    # Alterar um lancamento comum nao muda o cadastro de placas: todos os
    # escritores ja fazem o upsert da placa antes de chegar aqui. Limpar esses
    # caches a cada INSERT fazia a tela de cadastro reconstruir o registro de
    # placas percorrendo todas as tabelas do dashboard.
    if dataset == "placas":
        _PLATE_REGISTRY_CACHE["mtime"] = None
        _PLATE_REGISTRY_CACHE["df"] = None
        _PLACAS_CACHE["mtime"] = None
        _PLACAS_CACHE["df"] = None
    if dataset == "combustiveis":
        _TEXT_REGISTRY_CACHES["combustiveis"]["mtime"] = None
        _TEXT_REGISTRY_CACHES["combustiveis"]["df"] = None
    if dataset == "postos":
        _TEXT_REGISTRY_CACHES["postos"]["mtime"] = None
        _TEXT_REGISTRY_CACHES["postos"]["df"] = None

    if dataset == "combustivel_km":
        targets = ["combustivel", "combustivel_km"]
    elif dataset == "empilhadeira_horas":
        targets = ["empilhadeira_horas"]
    elif dataset == "manutencao":
        targets = ["manutencao", "pneus"]
    elif dataset == "placas":
        targets = [
            "combustivel",
            "combustivel_km",
            "empilhadeira_horas",
            "manutencao",
            "pneus",
            "pedagio",
            "aluguel_veiculos",
            "peso",
            "rodagem_rota",
            "rotas",
            "rota_entregas",
            "velocidade",
        ]
    elif dataset in {"combustiveis", "postos"}:
        targets = []
    else:
        targets = [dataset]
    for target in targets:
        cache = _CACHE_MAP.get(target)
        if not cache:
            continue
        cache["mtime"] = None
        cache["df"] = None
        if target == "combustivel":
            cache["km_rodados_mensal"] = None
    _OVERVIEW_CACHE["mtimes"] = None
    _OVERVIEW_CACHE["dados"] = None


def _record_cache_version(dataset: str):
    if dataset == "combustivel":
        return (_db_version("combustivel"), _db_version("combustivel_km"))
    if dataset == "pneus":
        return (_db_version("pneus"), _db_version("manutencao"))
    return _db_version(dataset)


def _snapshot_record_cache(dataset: str) -> dict | None:
    """Preserva um cache valido para que um INSERT possa ser aplicado localmente."""
    supported = {
        "combustivel",
        "combustivel_km",
        "empilhadeira_horas",
        "salarios_transporte",
        "diarias_equipe",
        "manutencao",
        "pneus",
        "hoteis",
        "pedagio",
        "aluguel_veiculos",
        "peso",
        "rodagem_rota",
        "velocidade",
    }
    if dataset not in supported:
        return None
    cache = _CACHE_MAP.get(dataset)
    if cache is None:
        return None
    expected_version = _record_cache_version(dataset)
    with cache["lock"]:
        cached = cache.get("df")
        if cached is None or cache.get("mtime") != expected_version:
            return None
        snapshot = {"df": cached.copy(), "extras": {}}
        if dataset == "combustivel":
            km = cache.get("km_rodados_mensal")
            snapshot["extras"]["km_rodados_mensal"] = km.copy() if isinstance(km, pd.DataFrame) else km
        return snapshot


def _cached_record_frame(dataset: str, prepared: dict) -> pd.DataFrame:
    columns = _DATASET_COLUMNS[dataset]
    frame = pd.DataFrame([{column: prepared.get(column) for column in columns}], columns=columns)

    if dataset == "combustivel":
        frame = _finalize_common(
            frame,
            date_columns=["Data"],
            numeric_columns=["Km Rodados", "Litros", "Custo"],
            text_columns=["Combustivel", "POSTOS"],
            plate_columns=["PLACA"],
        )
    elif dataset == "combustivel_km":
        frame = _finalize_common(frame, numeric_columns=["Km Rodados"], plate_columns=["PLACA"])
    elif dataset == "empilhadeira_horas":
        frame = _finalize_common(frame, numeric_columns=["Horas"], plate_columns=["PLACA"])
    elif dataset == "salarios_transporte":
        frame = _finalize_common(frame, numeric_columns=["Valor"])
    elif dataset == "diarias_equipe":
        frame = _finalize_common(
            frame,
            date_columns=["Inicio", "Fim"],
            numeric_columns=["Valor"],
            text_columns=["Colaborador", "Funcao", "Arquivo", "Hash Documento"],
        )
    elif dataset == "manutencao":
        frame = _finalize_common(
            frame,
            date_columns=["Data"],
            numeric_columns=["Custo"],
            text_columns=["OFICINA"],
            plate_columns=["PLACA"],
        )
        frame = frame.loc[~_pneu_legacy_mask(frame)].copy()
    elif dataset == "pneus":
        frame = _finalize_common(
            frame,
            date_columns=["Data"],
            numeric_columns=["Quantidade", "Custo"],
            text_columns=["Fornecedor", "Medida", "Observacao"],
            plate_columns=["PLACA"],
        )
    elif dataset == "hoteis":
        frame = _finalize_common(
            frame,
            date_columns=["Data"],
            numeric_columns=["Valor", "Dias"],
            text_columns=["Motorista", "Ajudante", "Cidade", "Hotel", "Tipo"],
        )
        frame["Categoria"] = frame["Categoria"].fillna("Transporte")
    elif dataset == "pedagio":
        frame = _finalize_common(
            frame,
            date_columns=["Data"],
            numeric_columns=["Custo"],
            text_columns=["Tipo"],
            plate_columns=["PLACA"],
        )
        frame["Tipo"] = frame["Tipo"].apply(_normalize_tipo_value).astype("string").fillna("Outros")
    elif dataset == "aluguel_veiculos":
        frame = _finalize_common(
            frame,
            date_columns=["Data", "Inicio", "Fim"],
            numeric_columns=["Custo"],
            text_columns=["Fornecedor", "Observacao"],
            plate_columns=["PLACA"],
            default_category="Vex",
        )
    elif dataset == "peso":
        frame = _finalize_common(
            frame,
            date_columns=["Data"],
            numeric_columns=["Peso", "Valor"],
            text_columns=["Cidade", "Rota"],
            plate_columns=["PLACA"],
        )
    elif dataset == "rodagem_rota":
        frame = _finalize_common(
            frame,
            numeric_columns=["Km Rodados"],
            text_columns=["Rota"],
            plate_columns=["PLACA"],
        )
        frame["Rota"] = frame["Rota"].astype("string").fillna("").str.strip().str.upper()
    elif dataset == "velocidade":
        numeric_columns = [
            "Distancia Km",
            "Velocidade Maxima",
            "Limite KmH",
            "Eventos Excesso",
            "Tempo Parado Min",
            "Meta Minutos",
        ]
        frame = _finalize_common(
            frame,
            date_columns=["Data", "Saida", "Chegada"],
            numeric_columns=numeric_columns,
            text_columns=["Identificador", "Motorista", "Rota", "Origem", "Destino", "Observacao"],
            plate_columns=["PLACA"],
        )
        for column in numeric_columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce").clip(lower=0)
    return frame[columns].copy()


def _matches_replace_value(series: pd.Series, value) -> pd.Series:
    if isinstance(value, (datetime, pd.Timestamp)):
        return pd.to_datetime(series, errors="coerce") == pd.to_datetime(value, errors="coerce")
    try:
        if pd.isna(value):
            return series.isna()
    except (TypeError, ValueError):
        pass
    return series.astype("string").fillna("").str.strip() == str(value).strip()


def _restore_record_cache_after_insert(
    dataset: str,
    prepared: dict,
    snapshot: dict | None,
    replace_keys: list[str] | None,
) -> None:
    """Atualiza a tabela em memoria sem buscar novamente todas as linhas no Neon."""
    if snapshot is None:
        return
    cache = _CACHE_MAP.get(dataset)
    if cache is None:
        return

    cached = snapshot["df"].copy()
    keys = [key for key in (replace_keys or []) if key in cached.columns and prepared.get(key) is not None]
    if keys and not cached.empty:
        replace_mask = pd.Series(True, index=cached.index)
        for key in keys:
            replace_mask &= _matches_replace_value(cached[key], prepared.get(key))
        cached = cached.loc[~replace_mask].copy()

    record = _cached_record_frame(dataset, prepared)
    if not record.empty:
        attrs = dict(cached.attrs)
        cached = pd.concat([cached, record], ignore_index=True)
        cached.attrs.update(attrs)

    with cache["lock"]:
        cache["mtime"] = _record_cache_version(dataset)
        cache["df"] = cached.copy()
        for key, value in snapshot.get("extras", {}).items():
            cache[key] = value.copy() if isinstance(value, pd.DataFrame) else value


def _normalize_insert_value(value):
    if isinstance(value, str) and value.strip() in ("", "Todos"):
        return None
    if isinstance(value, pd.Timestamp):
        return value.to_pydatetime()
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


def _prepare_insert_row(dataset: str, row: dict) -> dict:
    columns = _DATASET_COLUMNS[dataset]
    prepared = {column: _normalize_insert_value(row.get(column)) for column in columns}

    if prepared.get("Data") is not None and not prepared.get("Mes"):
        dt = pd.to_datetime(prepared["Data"], errors="coerce")
        if pd.notna(dt):
            prepared["Mes"] = dt.to_period("M").strftime("%Y-%m")

    if "PLACA" in prepared:
        prepared["PLACA"] = _normalize_insert_value(_normalize_plate_value(prepared["PLACA"]))
        if dataset == "placas" and not _is_plate_or_asset_identifier(prepared["PLACA"]):
            prepared["PLACA"] = None
    if "Tipo" in prepared and dataset == "pedagio":
        prepared["Tipo"] = _normalize_tipo_value(prepared["Tipo"])
    if "Combustivel" in prepared:
        prepared["Combustivel"] = _normalize_combustivel_value(prepared["Combustivel"])
    if "Categoria" in prepared:
        prepared["Categoria"] = _normalize_category_value(prepared["Categoria"])
    for collaborator_column in ("Motorista", "Ajudante"):
        if collaborator_column in prepared and prepared.get(collaborator_column):
            prepared[collaborator_column] = _canonical_collaborator_name(prepared[collaborator_column])
    if prepared.get("Rota"):
        prepared["Rota"] = _canonical_route_name(prepared["Rota"])
    if dataset == "aluguel_veiculos":
        prepared["Categoria"] = "Vex"
    if "Diaria" in prepared:
        diaria = pd.to_numeric(pd.Series([prepared["Diaria"]]), errors="coerce").iloc[0]
        prepared["Diaria"] = max(float(diaria), 0.0) if pd.notna(diaria) else 0.0
    if prepared.get("PLACA") and _is_stock_identifier(prepared["PLACA"]):
        prepared["Categoria"] = "Estoque"
    elif prepared.get("PLACA") and _is_forklift_identifier(prepared["PLACA"]):
        prepared["Categoria"] = "Empilhadeira"
    elif prepared.get("PLACA") and _is_equipment_identifier(prepared["PLACA"]):
        prepared["Categoria"] = "Equipamento"

    for column, value in list(prepared.items()):
        if isinstance(value, str):
            value = value.strip()
            prepared[column] = value or None
    return prepared


def _ensure_dataset_table(conn, dataset: str) -> None:
    if dataset not in DB_TABLES or dataset not in _DATASET_COLUMNS:
        return

    from sqlalchemy import text

    create_sql = {
        "placas": f"""
            CREATE TABLE IF NOT EXISTS {_quote_identifier(DB_TABLES["placas"])} (
                "PLACA" TEXT PRIMARY KEY,
                "Categoria" TEXT NOT NULL,
                "Diaria" DOUBLE PRECISION
            )
            """,
        "combustiveis": f"""
            CREATE TABLE IF NOT EXISTS {_quote_identifier(DB_TABLES["combustiveis"])} (
                "Combustivel" TEXT PRIMARY KEY
            )
            """,
        "postos": f"""
            CREATE TABLE IF NOT EXISTS {_quote_identifier(DB_TABLES["postos"])} (
                "POSTOS" TEXT PRIMARY KEY
            )
            """,
    }.get(dataset) or f"""
        CREATE TABLE IF NOT EXISTS {_quote_identifier(DB_TABLES[dataset])} (
            "__jr_schema_marker" TEXT
        )
        """

    conn.execute(text(create_sql))

    table = _quote_identifier(DB_TABLES[dataset])
    for column in _DATASET_COLUMNS[dataset]:
        sql_type = _COLUMN_SQL_TYPES.get(column, "TEXT")
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {_quote_identifier(column)} {sql_type}"))
    if dataset == "hoteis":
        conn.execute(
            text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS uq_dashboard_hoteis_reserva_id "
                f"ON {table} ({_quote_identifier('Reserva ID')})"
            )
        )
    if dataset == "rotas":
        # A primeira versao da tabela usava "KM Rodados" com letras maiusculas,
        # enquanto o mapa de tipos continha apenas "Km Rodados". No Neon isso
        # criou a coluna como TEXT. Converta automaticamente as tabelas que ja
        # existem antes de executar o upsert numerico.
        km_column_type = conn.execute(
            text(
                """
                SELECT data_type
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = :table_name
                  AND column_name = :column_name
                """
            ),
            {"table_name": DB_TABLES["rotas"], "column_name": "KM Rodados"},
        ).scalar()
        if km_column_type in {"text", "character varying", "character"}:
            conn.execute(
                text(
                    f"""
                    ALTER TABLE {table}
                    ALTER COLUMN "KM Rodados" TYPE DOUBLE PRECISION
                    USING CASE
                        WHEN NULLIF(BTRIM("KM Rodados"), '') IS NULL THEN NULL
                        WHEN REPLACE(BTRIM("KM Rodados"), ',', '.') ~ '^-?[0-9]+([.][0-9]+)?$'
                            THEN REPLACE(BTRIM("KM Rodados"), ',', '.')::DOUBLE PRECISION
                        ELSE NULL
                    END
                    """
                )
            )
        conn.execute(
            text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS uq_dashboard_rotas_rota_id "
                f"ON {table} ({_quote_identifier('Rota ID')})"
            )
        )
        conn.execute(
            text(
                f"CREATE INDEX IF NOT EXISTS ix_dashboard_rotas_hash_pdf "
                f"ON {table} ({_quote_identifier('Hash PDF')})"
            )
        )
    if dataset == "rota_entregas":
        conn.execute(
            text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS uq_dashboard_rota_entregas_id "
                f"ON {table} ({_quote_identifier('Entrega ID')})"
            )
        )
        conn.execute(
            text(
                f"CREATE INDEX IF NOT EXISTS ix_dashboard_rota_entregas_rota_id "
                f"ON {table} ({_quote_identifier('Rota ID')})"
            )
        )
    if dataset == "aluguel_veiculos":
        conn.execute(
            text(
                f"""
                UPDATE {table}
                SET "Inicio" = COALESCE("Inicio", "Data"),
                    "Fim" = COALESCE(
                        "Fim",
                        COALESCE("Inicio", "Data") + INTERVAL '1 month' - INTERVAL '1 day'
                    )
                WHERE "Data" IS NOT NULL
                  AND ("Inicio" IS NULL OR "Fim" IS NULL)
                """
            )
        )

def save_dashboard_record(dataset: str, row: dict, *, replace_keys: list[str] | None = None) -> str:
    if dataset not in DB_TABLES:
        raise ValueError(f"Conjunto de dados inválido: {dataset}")

    from sqlalchemy import text

    prepared = _prepare_insert_row(dataset, row)
    columns = [column for column, value in prepared.items() if value is not None]
    if not columns:
        raise ValueError("Nenhum dado valido para salvar.")

    table = _quote_identifier(DB_TABLES[dataset])
    column_sql = ", ".join(_quote_identifier(column) for column in columns)
    value_refs, value_params = _bind_columns(columns, prepared, "value")
    value_sql = ", ".join(value_refs[column] for column in columns)
    version = datetime.now(timezone.utc).isoformat()
    cache_snapshot = _snapshot_record_cache(dataset)

    plate_registry_changed = dataset == "placas"
    text_registry_changed: set[str] = set()
    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, dataset)
        if replace_keys:
            keys = [key for key in replace_keys if key in prepared and prepared.get(key) is not None]
            if keys:
                replace_refs, replace_params = _bind_columns(keys, prepared, "replace")
                where_sql = " AND ".join(f"{_quote_identifier(key)} = {replace_refs[key]}" for key in keys)
                conn.execute(
                    text(f"DELETE FROM {table} WHERE {where_sql}"),
                    replace_params,
                )
        conn.execute(text(f"INSERT INTO {table} ({column_sql}) VALUES ({value_sql})"), value_params)
        if dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"} and prepared.get("PLACA") and prepared.get("Categoria"):
            _ensure_dataset_table(conn, "placas")
            placas_table = _quote_identifier(DB_TABLES["placas"])
            registry_result = conn.execute(
                text(
                    f"""
                    INSERT INTO {placas_table} ("PLACA", "Categoria")
                    VALUES (:placa, :categoria)
                    ON CONFLICT ("PLACA")
                    DO UPDATE SET "Categoria" = EXCLUDED."Categoria"
                    WHERE {placas_table}."Categoria" IS DISTINCT FROM EXCLUDED."Categoria"
                    """
                ),
                {"placa": prepared["PLACA"], "categoria": prepared["Categoria"]},
            )
            plate_registry_changed = max(registry_result.rowcount or 0, 0) > 0
            if plate_registry_changed:
                _write_metadata(conn, "placas.version", version)
        if dataset == "combustivel":
            registry_targets = (
                ("combustiveis", "Combustivel", prepared.get("Combustivel")),
                ("postos", "POSTOS", prepared.get("POSTOS")),
            )
            for registry_dataset, column, value in registry_targets:
                if not value:
                    continue
                _ensure_dataset_table(conn, registry_dataset)
                registry_table = _quote_identifier(DB_TABLES[registry_dataset])
                quoted_column = _quote_identifier(column)
                registry_result = conn.execute(
                    text(
                        f"""
                        INSERT INTO {registry_table} ({quoted_column})
                        VALUES (:value)
                        ON CONFLICT ({quoted_column}) DO NOTHING
                        """
                    ),
                    {"value": value},
                )
                if max(registry_result.rowcount or 0, 0) > 0:
                    text_registry_changed.add(registry_dataset)
                    _write_metadata(conn, f"{registry_dataset}.version", version)
        _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, "import.version", version)

    if plate_registry_changed:
        _clear_dataset_cache("placas")
    _clear_dataset_cache(dataset)
    _restore_record_cache_after_insert(dataset, prepared, cache_snapshot, replace_keys)
    for registry_dataset in text_registry_changed:
        _clear_dataset_cache(registry_dataset)
    return version


def replace_dashboard_records(
    dataset: str,
    rows: list[dict],
    *,
    progress_callback: ImportProgressCallback | None = None,
) -> str:
    if dataset not in DB_TABLES or dataset not in _DATASET_COLUMNS:
        raise ValueError(f"Conjunto de dados inválido: {dataset}")

    from sqlalchemy import text

    columns = _DATASET_COLUMNS[dataset]
    prepared_rows = []
    _report_import_progress(progress_callback, 0, len(rows), "Preparando registros", start=0.0, end=0.15)
    for row_index, row in enumerate(rows, start=1):
        prepared = _prepare_insert_row(dataset, row)
        if any(prepared.get(column) is not None for column in columns):
            prepared_rows.append(prepared)
        _report_import_progress(progress_callback, row_index, len(rows), "Preparando registros", start=0.0, end=0.15)

    table = _quote_identifier(DB_TABLES[dataset])
    column_sql = ", ".join(_quote_identifier(column) for column in columns)
    version = datetime.now(timezone.utc).isoformat()
    text_registry_changed: set[str] = set()

    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, dataset)
        _report_import_progress(progress_callback, 1, 1, "Substituindo dados anteriores", start=0.15, end=0.22)
        if dataset == "hoteis":
            # Registros sincronizados pertencem ao sistema de reservas. O editor
            # manual so regrava as linhas historicas que nao possuem UUID.
            # Linhas sincronizadas pertencem ao sistema de reservas e nao podem
            # ser recriadas sem seu UUID pelo editor manual do dashboard.
            conn.execute(text(f"DELETE FROM {table} WHERE {_quote_identifier('Reserva ID')} IS NULL"))
        else:
            conn.execute(text(f"DELETE FROM {table}"))
        for row_index, prepared in enumerate(prepared_rows, start=1):
            value_refs, value_params = _bind_columns(columns, prepared, "value")
            value_sql = ", ".join(value_refs[column] for column in columns)
            conn.execute(text(f"INSERT INTO {table} ({column_sql}) VALUES ({value_sql})"), value_params)

            if dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"} and prepared.get("PLACA") and prepared.get("Categoria"):
                _ensure_dataset_table(conn, "placas")
                placas_table = _quote_identifier(DB_TABLES["placas"])
                conn.execute(
                    text(
                        f"""
                        INSERT INTO {placas_table} ("PLACA", "Categoria")
                        VALUES (:placa, :categoria)
                        ON CONFLICT ("PLACA")
                        DO UPDATE SET "Categoria" = EXCLUDED."Categoria"
                        """
                    ),
                    {"placa": prepared["PLACA"], "categoria": prepared["Categoria"]},
                )

            if dataset == "combustivel":
                registry_targets = (
                    ("combustiveis", "Combustivel", prepared.get("Combustivel")),
                    ("postos", "POSTOS", prepared.get("POSTOS")),
                )
                for registry_dataset, column, value in registry_targets:
                    if not value:
                        continue
                    text_registry_changed.add(registry_dataset)
                    _ensure_dataset_table(conn, registry_dataset)
                    registry_table = _quote_identifier(DB_TABLES[registry_dataset])
                    quoted_column = _quote_identifier(column)
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO {registry_table} ({quoted_column})
                            VALUES (:value)
                            ON CONFLICT ({quoted_column}) DO NOTHING
                            """
                        ),
                        {"value": value},
                    )
                    _write_metadata(conn, f"{registry_dataset}.version", version)
            _report_import_progress(
                progress_callback,
                row_index,
                len(prepared_rows),
                "Gravando no banco de dados",
                start=0.22,
                end=0.94,
            )

        if dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"}:
            _write_metadata(conn, "placas.version", version)
        _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, "import.version", version)

    _report_import_progress(progress_callback, 1, 1, "Atualizando os dashboards", start=0.94, end=1.0)

    if dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"}:
        _clear_dataset_cache("placas")
    _clear_dataset_cache(dataset)
    for registry_dataset in text_registry_changed:
        _clear_dataset_cache(registry_dataset)
    return version


def append_dashboard_records(
    dataset: str,
    rows: list[dict],
    *,
    update_plate_registry: bool = True,
    progress_callback: ImportProgressCallback | None = None,
) -> str:
    if dataset not in DB_TABLES or dataset not in _DATASET_COLUMNS:
        raise ValueError(f"Conjunto de dados inválido: {dataset}")

    from sqlalchemy import text

    columns = _DATASET_COLUMNS[dataset]
    prepared_rows = []
    _report_import_progress(progress_callback, 0, len(rows), "Preparando registros", start=0.0, end=0.15)
    for row_index, row in enumerate(rows, start=1):
        prepared = _prepare_insert_row(dataset, row)
        if any(prepared.get(column) is not None for column in columns):
            prepared_rows.append(prepared)
        _report_import_progress(progress_callback, row_index, len(rows), "Preparando registros", start=0.0, end=0.15)
    if not prepared_rows:
        raise ValueError("Nenhum dado valido para salvar.")

    table = _quote_identifier(DB_TABLES[dataset])
    column_sql = ", ".join(_quote_identifier(column) for column in columns)
    version = datetime.now(timezone.utc).isoformat()
    text_registry_changed: set[str] = set()

    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, dataset)
        for row_index, prepared in enumerate(prepared_rows, start=1):
            value_refs, value_params = _bind_columns(columns, prepared, "value")
            value_sql = ", ".join(value_refs[column] for column in columns)
            conn.execute(text(f"INSERT INTO {table} ({column_sql}) VALUES ({value_sql})"), value_params)

            if update_plate_registry and dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"} and prepared.get("PLACA") and prepared.get("Categoria"):
                _ensure_dataset_table(conn, "placas")
                placas_table = _quote_identifier(DB_TABLES["placas"])
                conn.execute(
                    text(
                        f"""
                        INSERT INTO {placas_table} ("PLACA", "Categoria")
                        VALUES (:placa, :categoria)
                        ON CONFLICT ("PLACA")
                        DO UPDATE SET "Categoria" = EXCLUDED."Categoria"
                        """
                    ),
                    {"placa": prepared["PLACA"], "categoria": prepared["Categoria"]},
                )

            if dataset == "combustivel":
                registry_targets = (
                    ("combustiveis", "Combustivel", prepared.get("Combustivel")),
                    ("postos", "POSTOS", prepared.get("POSTOS")),
                )
                for registry_dataset, column, value in registry_targets:
                    if not value:
                        continue
                    text_registry_changed.add(registry_dataset)
                    _ensure_dataset_table(conn, registry_dataset)
                    registry_table = _quote_identifier(DB_TABLES[registry_dataset])
                    quoted_column = _quote_identifier(column)
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO {registry_table} ({quoted_column})
                            VALUES (:value)
                            ON CONFLICT ({quoted_column}) DO NOTHING
                            """
                        ),
                        {"value": value},
                    )
                    _write_metadata(conn, f"{registry_dataset}.version", version)
            _report_import_progress(
                progress_callback,
                row_index,
                len(prepared_rows),
                "Gravando no banco de dados",
                start=0.15,
                end=0.94,
            )

        if update_plate_registry and dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"}:
            _write_metadata(conn, "placas.version", version)
        _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, "import.version", version)

    _report_import_progress(progress_callback, 1, 1, "Atualizando os dashboards", start=0.94, end=1.0)

    if update_plate_registry and dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"}:
        _clear_dataset_cache("placas")
    _clear_dataset_cache(dataset)
    for registry_dataset in text_registry_changed:
        _clear_dataset_cache(registry_dataset)
    return version


def _import_record_key(columns: list[str], row: dict) -> tuple:
    """Cria uma chave estavel para comparar registros da planilha com o Neon."""
    key = []
    for column in columns:
        value = _normalize_insert_value(row.get(column))
        if value is None:
            key.append(None)
            continue
        if column == "Data":
            parsed = pd.to_datetime(value, errors="coerce")
            key.append(parsed.date().isoformat() if pd.notna(parsed) else str(value).strip())
            continue
        if _COLUMN_SQL_TYPES.get(column) == "DOUBLE PRECISION":
            numeric = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
            key.append(round(float(numeric), 6) if pd.notna(numeric) else None)
            continue
        key.append(str(value).strip() if isinstance(value, str) else value)
    return tuple(key)


def append_missing_dashboard_records(
    dataset: str,
    rows: list[dict],
    *,
    update_plate_registry: bool = True,
    progress_callback: ImportProgressCallback | None = None,
) -> tuple[list[dict], int]:
    """Insere somente o que falta, em uma única transação atômica."""
    if dataset not in DB_TABLES or dataset not in _DATASET_COLUMNS:
        raise ValueError(f"Conjunto de dados inválido: {dataset}")

    from sqlalchemy import text

    columns = _DATASET_COLUMNS[dataset]
    prepared_rows = []
    _report_import_progress(progress_callback, 0, len(rows), "Preparando registros", start=0.0, end=0.15)
    for row_index, row in enumerate(rows, start=1):
        prepared = _prepare_insert_row(dataset, row)
        if any(prepared.get(column) is not None for column in columns):
            prepared_rows.append(prepared)
        _report_import_progress(progress_callback, row_index, len(rows), "Preparando registros", start=0.0, end=0.15)
    if not prepared_rows:
        raise ValueError("Nenhum dado valido para salvar.")

    table = _quote_identifier(DB_TABLES[dataset])
    quoted_columns = ", ".join(_quote_identifier(column) for column in columns)
    version = datetime.now(timezone.utc).isoformat()
    inserted_rows: list[dict] = []
    skipped = 0
    text_registry_changed: set[str] = set()

    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, dataset)
        conn.execute(text(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE"))
        months = sorted(
            {
                str(row.get("Mes") or "").strip()
                for row in prepared_rows
                if str(row.get("Mes") or "").strip()
            }
        )
        select_sql = f"SELECT {quoted_columns} FROM {table}"
        select_params = {}
        if "Mes" in columns and months:
            month_refs = []
            for index, month in enumerate(months):
                name = f"month_{index}"
                month_refs.append(f":{name}")
                select_params[name] = month
            select_sql += f' WHERE "Mes" IN ({", ".join(month_refs)})'
        existing = conn.execute(text(select_sql), select_params).mappings().all()
        _report_import_progress(progress_callback, 1, 1, "Conferindo registros existentes", start=0.15, end=0.35)
        existing_counts = Counter(
            _import_record_key(columns, dict(row))
            for row in existing
        )

        for row_index, prepared in enumerate(prepared_rows, start=1):
            key = _import_record_key(columns, prepared)
            if existing_counts[key] > 0:
                existing_counts[key] -= 1
                skipped += 1
            else:
                inserted_rows.append(prepared)
            _report_import_progress(
                progress_callback,
                row_index,
                len(prepared_rows),
                "Separando somente os registros novos",
                start=0.35,
                end=0.55,
            )

        if inserted_rows:
            parameter_names = {column: f"value_{index}" for index, column in enumerate(columns)}
            value_sql = ", ".join(f":{parameter_names[column]}" for column in columns)
            insert_params = [
                {parameter_names[column]: row.get(column) for column in columns}
                for row in inserted_rows
            ]
            conn.execute(
                text(f"INSERT INTO {table} ({quoted_columns}) VALUES ({value_sql})"),
                insert_params,
            )
            _report_import_progress(progress_callback, 1, 1, "Gravando no banco de dados", start=0.55, end=0.82)

            if update_plate_registry and dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "rotas"}:
                plate_categories = {
                    str(row["PLACA"]): str(row["Categoria"])
                    for row in inserted_rows
                    if row.get("PLACA") and row.get("Categoria")
                }
                if plate_categories:
                    _ensure_dataset_table(conn, "placas")
                    placas_table = _quote_identifier(DB_TABLES["placas"])
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO {placas_table} ("PLACA", "Categoria")
                            VALUES (:placa, :categoria)
                            ON CONFLICT ("PLACA")
                            DO UPDATE SET "Categoria" = EXCLUDED."Categoria"
                            """
                        ),
                        [
                            {"placa": plate, "categoria": category}
                            for plate, category in plate_categories.items()
                        ],
                    )
                    _write_metadata(conn, "placas.version", version)

            if dataset == "combustivel":
                registry_values = {
                    "combustiveis": {
                        str(row["Combustivel"]).strip()
                        for row in inserted_rows
                        if row.get("Combustivel")
                    },
                    "postos": {
                        str(row["POSTOS"]).strip()
                        for row in inserted_rows
                        if row.get("POSTOS")
                    },
                }
                for registry_dataset, values in registry_values.items():
                    if not values:
                        continue
                    column = "Combustivel" if registry_dataset == "combustiveis" else "POSTOS"
                    text_registry_changed.add(registry_dataset)
                    _ensure_dataset_table(conn, registry_dataset)
                    registry_table = _quote_identifier(DB_TABLES[registry_dataset])
                    quoted_column = _quote_identifier(column)
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO {registry_table} ({quoted_column})
                            VALUES (:value)
                            ON CONFLICT ({quoted_column}) DO NOTHING
                            """
                        ),
                        [{"value": value} for value in sorted(values)],
                    )
                    _write_metadata(conn, f"{registry_dataset}.version", version)

            _write_metadata(conn, f"{dataset}.version", version)
            _write_metadata(conn, "import.version", version)

    _report_import_progress(progress_callback, 1, 1, "Atualizando os dashboards", start=0.82, end=1.0)

    if inserted_rows:
        if update_plate_registry and dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "rotas"}:
            _clear_dataset_cache("placas")
        _clear_dataset_cache(dataset)
        for registry_dataset in text_registry_changed:
            _clear_dataset_cache(registry_dataset)
    return inserted_rows, skipped


def upsert_dashboard_records(
    dataset: str,
    rows: list[dict],
    *,
    replace_keys: list[str],
    progress_callback: ImportProgressCallback | None = None,
) -> str:
    """Insere várias linhas substituindo a combinação informada, em uma transação."""
    if dataset not in DB_TABLES or dataset not in _DATASET_COLUMNS:
        raise ValueError(f"Conjunto de dados inválido: {dataset}")
    keys = [key for key in replace_keys if key in _DATASET_COLUMNS[dataset]]
    if not keys:
        raise ValueError("Informe ao menos uma chave válida para substituir os registros.")

    from sqlalchemy import text

    columns = _DATASET_COLUMNS[dataset]
    prepared_rows = []
    _report_import_progress(progress_callback, 0, len(rows), "Preparando registros", start=0.0, end=0.15)
    for row_index, row in enumerate(rows, start=1):
        prepared = _prepare_insert_row(dataset, row)
        if any(prepared.get(column) is not None for column in columns):
            if any(prepared.get(key) is None for key in keys):
                raise ValueError("Todas as chaves de substituicao devem estar preenchidas.")
            prepared_rows.append(prepared)
        _report_import_progress(progress_callback, row_index, len(rows), "Preparando registros", start=0.0, end=0.15)
    if not prepared_rows:
        raise ValueError("Nenhum dado valido para salvar.")

    table = _quote_identifier(DB_TABLES[dataset])
    column_sql = ", ".join(_quote_identifier(column) for column in columns)
    version = datetime.now(timezone.utc).isoformat()
    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, dataset)
        for index, prepared in enumerate(prepared_rows):
            replace_refs, replace_params = _bind_columns(keys, prepared, f"replace_{index}")
            where_sql = " AND ".join(
                f"{_quote_identifier(key)} = {replace_refs[key]}" for key in keys
            )
            conn.execute(text(f"DELETE FROM {table} WHERE {where_sql}"), replace_params)
            value_refs, value_params = _bind_columns(columns, prepared, f"value_{index}")
            value_sql = ", ".join(value_refs[column] for column in columns)
            conn.execute(
                text(f"INSERT INTO {table} ({column_sql}) VALUES ({value_sql})"),
                value_params,
            )
            _report_import_progress(
                progress_callback,
                index + 1,
                len(prepared_rows),
                "Substituindo e gravando registros",
                start=0.15,
                end=0.94,
            )
        _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, "import.version", version)

    _report_import_progress(progress_callback, 1, 1, "Atualizando os dashboards", start=0.94, end=1.0)

    _clear_dataset_cache(dataset)
    return version


def replace_diarias_equipe_periods(
    rows: list[dict],
    *,
    progress_callback: ImportProgressCallback | None = None,
) -> tuple[int, int]:
    """Substitui, em lote, somente as quinzenas presentes na planilha enviada."""
    dataset = "diarias_equipe"
    columns = _DATASET_COLUMNS[dataset]
    prepared_rows: list[dict] = []
    periods: set[tuple[date, date]] = set()
    _report_import_progress(progress_callback, 0, len(rows), "Validando colaboradores e valores", start=0.0, end=0.12)
    for row_index, row in enumerate(rows, start=1):
        prepared = _prepare_insert_row(dataset, row)
        start = pd.to_datetime(prepared.get("Inicio"), errors="coerce")
        end = pd.to_datetime(prepared.get("Fim"), errors="coerce")
        collaborator = str(prepared.get("Colaborador") or "").strip()
        value = pd.to_numeric(prepared.get("Valor"), errors="coerce")
        if pd.isna(start) or pd.isna(end) or not collaborator or pd.isna(value) or float(value) < 0:
            raise ValueError("Todas as linhas precisam de período, colaborador e valor não negativo.")
        prepared["Inicio"] = start.date()
        prepared["Fim"] = end.date()
        prepared["Mes"] = f"{end.year}-{end.month:02d}"
        prepared["Colaborador"] = collaborator
        prepared["Valor"] = float(value)
        prepared_rows.append(prepared)
        periods.add((start.date(), end.date()))
        _report_import_progress(
            progress_callback,
            row_index,
            len(rows),
            "Validando colaboradores e valores",
            start=0.0,
            end=0.12,
        )
    if not prepared_rows:
        raise ValueError("Nenhuma diária válida para salvar.")

    from sqlalchemy import text

    table = _quote_identifier(DB_TABLES[dataset])
    column_sql = ", ".join(_quote_identifier(column) for column in columns)
    version = datetime.now(timezone.utc).isoformat()
    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, dataset)
        for index, (start, end) in enumerate(sorted(periods)):
            conn.execute(
                text(
                    f'DELETE FROM {table} '
                    f'WHERE CAST("Inicio" AS DATE) <= CAST(:end_{index} AS DATE) '
                    f'AND CAST("Fim" AS DATE) >= CAST(:start_{index} AS DATE)'
                ),
                {f"start_{index}": start, f"end_{index}": end},
            )
            _report_import_progress(
                progress_callback,
                index + 1,
                len(periods),
                "Substituindo as quinzenas selecionadas",
                start=0.12,
                end=0.22,
            )
        for index, prepared in enumerate(prepared_rows):
            value_refs, value_params = _bind_columns(columns, prepared, f"daily_{index}")
            value_sql = ", ".join(value_refs[column] for column in columns)
            conn.execute(
                text(f"INSERT INTO {table} ({column_sql}) VALUES ({value_sql})"),
                value_params,
            )
            _report_import_progress(
                progress_callback,
                index + 1,
                len(prepared_rows),
                "Gravando colaboradores no banco de dados",
                start=0.22,
                end=0.96,
            )
        _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, "import.version", version)

    _report_import_progress(progress_callback, 1, 1, "Atualizando os dashboards", start=0.96, end=1.0)

    _clear_dataset_cache(dataset)
    return len(prepared_rows), len(periods)


def load_peso_route_template() -> pd.DataFrame:
    """Return one route row per peso record, preserving its database order."""
    from sqlalchemy import text

    table = _quote_identifier(DB_TABLES["peso"])
    try:
        engine = _db_engine()
        with engine.begin() as conn:
            _ensure_dataset_table(conn, "peso")
        df = pd.read_sql_query(
            text(
                f"""
                SELECT
                    "Data",
                    "Mes",
                    "PLACA",
                    COALESCE("Rota", '') AS "Rota"
                FROM {table}
                WHERE "Data" IS NOT NULL
                  AND COALESCE(TRIM("PLACA"), '') <> ''
                ORDER BY CAST("Data" AS DATE), "PLACA", ctid
                """
            ),
            engine,
        )
    except Exception as exc:
        raise RuntimeError("Não foi possível carregar as datas de peso no Neon.") from exc

    df["Data"] = pd.to_datetime(df.get("Data"), errors="coerce")
    return df[["Data", "Mes", "PLACA", "Rota"]].copy()


def _prepare_peso_route_rows(rows: list[dict]) -> list[dict]:
    prepared: list[dict] = []
    for index, row in enumerate(rows, start=2):
        parsed_date = pd.to_datetime(row.get("Data"), dayfirst=True, errors="coerce")
        normalized_plate = _normalize_plate_value(row.get("PLACA"))
        plate = "" if pd.isna(normalized_plate) else str(normalized_plate).strip()
        route = str(row.get("Rota") or "").strip().upper()
        if pd.isna(parsed_date):
            raise ValueError(f"Linha {index}: data inválida.")
        if not plate:
            raise ValueError(f"Linha {index}: placa não preenchida.")
        route_date = parsed_date.date()
        prepared.append({"Data": route_date, "PLACA": plate, "Rota": route})
    if not prepared:
        raise ValueError("Nenhuma rota válida para importar.")
    return prepared


def _peso_route_plate_match_key(value) -> str:
    normalized = _normalize_plate_value(value)
    if pd.isna(normalized):
        return ""
    return str(normalized).translate(str.maketrans({"I": "1", "L": "1", "O": "0", "Q": "0"}))


def _match_peso_route_rows(
    conn,
    rows: list[dict],
    *,
    lock: bool,
) -> tuple[list[dict], list[str], list[str]]:
    from sqlalchemy import text

    prepared = _prepare_peso_route_rows(rows)
    grouped: dict[tuple[object, str], list[dict]] = defaultdict(list)
    for row in prepared:
        grouped[(row["Data"], row["PLACA"])].append(row)

    table = _quote_identifier(DB_TABLES["peso"])
    matches: list[dict] = []
    errors: list[str] = []
    warnings: list[str] = []
    lock_sql = " FOR UPDATE" if lock else ""
    for (route_date, plate), route_rows in grouped.items():
        def load_candidates(candidate_plate: str):
            return conn.execute(
                text(
                    f"""
                    SELECT
                        ctid::text AS "__row_id",
                        "Data",
                        "Cidade",
                        "PLACA",
                        "Categoria",
                        "Peso",
                        "Valor",
                        "Rota" AS "RotaAtual"
                    FROM {table}
                    WHERE CAST("Data" AS DATE) = :route_date
                      AND "PLACA" = :plate
                    ORDER BY ctid
                    {lock_sql}
                    """
                ),
                {"route_date": route_date, "plate": candidate_plate},
            ).mappings().all()

        matched_plate = plate
        candidates = load_candidates(matched_plate)
        if not candidates:
            available_rows = conn.execute(
                text(
                    f"""
                    SELECT DISTINCT "PLACA"
                    FROM {table}
                    WHERE CAST("Data" AS DATE) = :route_date
                      AND COALESCE(TRIM("PLACA"), '') <> ''
                    ORDER BY "PLACA"
                    """
                ),
                {"route_date": route_date},
            ).scalars().all()
            available_plates = [str(value).strip() for value in available_rows if str(value or "").strip()]
            input_key = _peso_route_plate_match_key(plate)
            similar_plates = [
                value for value in available_plates if _peso_route_plate_match_key(value) == input_key
            ]
            if len(similar_plates) == 1:
                matched_plate = similar_plates[0]
                candidates = load_candidates(matched_plate)
            elif len(similar_plates) > 1:
                errors.append(
                    f"{route_date.strftime('%d/%m/%Y')} - {plate}: placa ambigua. "
                    f"Pode corresponder a {', '.join(similar_plates)}."
                )
                continue
            else:
                available_text = ", ".join(available_plates[:8])
                if len(available_plates) > 8:
                    available_text += ", ..."
                detail = (
                    f" Placas cadastradas nessa data: {available_text}."
                    if available_text
                    else " Não há placas cadastradas nessa data."
                )
                warnings.append(
                    f"{route_date.strftime('%d/%m/%Y')} - {plate}: nenhum registro de peso encontrado."
                    f"{detail} {len(route_rows)} linha(s) sera(ao) ignorada(s)."
                )
                continue

        if len(candidates) != len(route_rows):
            errors.append(
                f"{route_date.strftime('%d/%m/%Y')} - {plate}"
                f"{f' (cadastrada como {matched_plate})' if matched_plate != plate else ''}: "
                f"{len(route_rows)} linha(s) na planilha e {len(candidates)} registro(s) de peso."
            )
            continue

        for route_row, candidate in zip(route_rows, candidates):
            match = dict(candidate)
            match["Data"] = route_date
            match["PLACAInformada"] = plate
            match["Rota"] = route_row["Rota"]
            matches.append(match)
    return matches, errors, warnings


def preview_peso_route_updates(rows: list[dict]) -> dict:
    engine = _db_engine()
    with engine.begin() as conn:
        _ensure_dataset_table(conn, "peso")
        matches, errors, warnings = _match_peso_route_rows(conn, rows, lock=False)
    public_matches = [{key: value for key, value in row.items() if key != "__row_id"} for row in matches]
    return {"matches": public_matches, "errors": errors, "warnings": warnings}


def update_peso_routes(
    rows: list[dict],
    *,
    progress_callback: ImportProgressCallback | None = None,
) -> int:
    from sqlalchemy import text

    table = _quote_identifier(DB_TABLES["peso"])
    version = datetime.now(timezone.utc).isoformat()
    engine = _db_engine()
    with engine.begin() as conn:
        _ensure_dataset_table(conn, "peso")
        _report_import_progress(progress_callback, 1, 4, "Conferindo datas e placas", start=0.0, end=1.0)
        matches, errors, _warnings = _match_peso_route_rows(conn, rows, lock=True)
        if errors:
            raise ValueError("A importação foi cancelada. " + " ".join(errors))

        if matches:
            _report_import_progress(progress_callback, 2, 4, "Localizando entregas correspondentes", start=0.0, end=1.0)
            conn.execute(
                text(
                    f"""
                    UPDATE {table}
                    SET "Rota" = :route
                    WHERE ctid = CAST(:row_id AS tid)
                    """
                ),
                [{"route": match["Rota"], "row_id": match["__row_id"]} for match in matches],
            )
        _report_import_progress(progress_callback, 3, 4, "Gravando rotas nas entregas", start=0.0, end=1.0)

        _write_metadata(conn, "peso.version", version)
        _write_metadata(conn, "import.version", version)

    _report_import_progress(progress_callback, 4, 4, "Atualizando os dashboards")

    _clear_dataset_cache("peso")
    return len(matches)


def delete_matching_dashboard_records(dataset: str, rows: list[dict]) -> int:
    if dataset not in DB_TABLES or dataset not in _DATASET_COLUMNS:
        raise ValueError(f"Conjunto de dados inválido: {dataset}")

    from sqlalchemy import text

    columns = _DATASET_COLUMNS[dataset]
    prepared_rows = []
    for row in rows:
        prepared = _prepare_insert_row(dataset, row)
        if any(prepared.get(column) is not None for column in columns):
            prepared_rows.append(prepared)
    if not prepared_rows:
        raise ValueError("Nenhum dado valido para apagar.")

    table = _quote_identifier(DB_TABLES[dataset])
    version = datetime.now(timezone.utc).isoformat()
    deleted = 0

    with _db_engine().begin() as conn:
        for prepared in prepared_rows:
            match_refs, match_params = _bind_columns(columns, prepared, "match")
            where_sql = " AND ".join(f"{_quote_identifier(column)} IS NOT DISTINCT FROM {match_refs[column]}" for column in columns)
            result = conn.execute(
                text(
                    f"""
                    DELETE FROM {table}
                    WHERE ctid IN (
                        SELECT ctid FROM {table}
                        WHERE {where_sql}
                        LIMIT 1
                    )
                    """
                ),
                match_params,
            )
            deleted += max(result.rowcount or 0, 0)

        if dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"}:
            _write_metadata(conn, "placas.version", version)
        _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, "import.version", version)

    if dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"}:
        _clear_dataset_cache("placas")
    _clear_dataset_cache(dataset)
    return deleted


def delete_dashboard_month(dataset: str, mes: str) -> int:
    if dataset not in DB_TABLES or dataset not in _DATASET_COLUMNS:
        raise ValueError(f"Conjunto de dados inválido: {dataset}")

    mes_value = str(mes or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}", mes_value):
        raise ValueError("Mês inválido. Use o formato YYYY-MM.")
    year, month = (int(part) for part in mes_value.split("-"))
    start_date = datetime(year, month, 1)
    end_date = datetime(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1)

    from sqlalchemy import text

    table = _quote_identifier(DB_TABLES[dataset])
    version = datetime.now(timezone.utc).isoformat()

    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, dataset)
        if "Data" in _DATASET_COLUMNS[dataset]:
            delete_sql = f"DELETE FROM {table} WHERE \"Mes\" = :mes OR (\"Data\" >= :start_date AND \"Data\" < :end_date)"
            params = {"mes": mes_value, "start_date": start_date, "end_date": end_date}
        else:
            delete_sql = f"DELETE FROM {table} WHERE \"Mes\" = :mes"
            params = {"mes": mes_value}
        result = conn.execute(text(delete_sql), params)
        deleted = max(result.rowcount or 0, 0)

        if dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"}:
            _write_metadata(conn, "placas.version", version)
        _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, "import.version", version)

    if dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"}:
        _clear_dataset_cache("placas")
    _clear_dataset_cache(dataset)
    return deleted


def delete_dashboard_all(dataset: str) -> int:
    if dataset not in DB_TABLES or dataset not in _DATASET_COLUMNS:
        raise ValueError(f"Conjunto de dados inválido: {dataset}")

    from sqlalchemy import text

    table = _quote_identifier(DB_TABLES[dataset])
    version = datetime.now(timezone.utc).isoformat()

    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, dataset)
        result = conn.execute(text(f"DELETE FROM {table}"))
        deleted = max(result.rowcount or 0, 0)

        if dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"}:
            _write_metadata(conn, "placas.version", version)
        _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, "import.version", version)

    if dataset in {"combustivel", "manutencao", "pneus", "pedagio", "peso", "velocidade", "rotas"}:
        _clear_dataset_cache("placas")
    _clear_dataset_cache(dataset)
    return deleted


def _month_sequence(start_mes: str, end_mes: str) -> list[str]:
    if not re.fullmatch(r"\d{4}-\d{2}", str(start_mes or "")) or not re.fullmatch(r"\d{4}-\d{2}", str(end_mes or "")):
        raise ValueError("Período inválido. Use o formato YYYY-MM.")
    start_year, start_month = (int(part) for part in start_mes.split("-"))
    end_year, end_month = (int(part) for part in end_mes.split("-"))
    cursor = datetime(start_year, start_month, 1)
    end = datetime(end_year, end_month, 1)
    if cursor > end:
        raise ValueError("Período inicial maior que o final.")

    months = []
    while cursor <= end:
        months.append(cursor.strftime("%Y-%m"))
        cursor = datetime(cursor.year + (1 if cursor.month == 12 else 0), 1 if cursor.month == 12 else cursor.month + 1, 1)
    return months


def _insurance_cycle_dates(start_date: date, end_date: date) -> list[date]:
    """Retorna uma parcela por ciclo mensal, sem duplicar o mês do vencimento anual."""
    if start_date > end_date:
        raise ValueError("A data inicial não pode ser posterior à data final.")
    if start_date == end_date:
        return [start_date]

    dates: list[date] = []
    offset = 0
    while True:
        cycle_date = (pd.Timestamp(start_date) + pd.DateOffset(months=offset)).date()
        if cycle_date >= end_date:
            break
        dates.append(cycle_date)
        offset += 1
    return dates or [start_date]


def _allocate_insurance_total(total_value: float, installment_count: int) -> list[float]:
    """Divide o total em centavos e preserva exatamente a soma informada."""
    if installment_count <= 0:
        raise ValueError("O seguro precisa ter pelo menos uma parcela mensal.")
    total_cents = int(round(float(total_value) * 100))
    if total_cents <= 0:
        raise ValueError("Informe um valor total de seguro maior que zero.")
    base_cents, remainder = divmod(total_cents, installment_count)
    return [(base_cents + (1 if index < remainder else 0)) / 100 for index in range(installment_count)]


def redistribute_pedagio_seguros_period(
    start_mes: str = "2025-10",
    end_mes: str = "2026-10",
    *,
    source_tipos: list[str] | None = None,
    source_meses: list[str] | None = None,
) -> dict:
    months = _month_sequence(start_mes, end_mes)
    if not months:
        raise ValueError("Período sem meses para aplicar.")

    from sqlalchemy import text

    normalized_source_tipos = {_normalize_tipo_value(tipo) for tipo in (source_tipos or ["Seguro"]) if str(tipo or "").strip()}
    if not normalized_source_tipos:
        raise ValueError("Selecione pelo menos um tipo atual para ajustar.")
    normalized_source_meses = {str(mes).strip() for mes in (source_meses or []) if str(mes or "").strip()}

    table = _quote_identifier(DB_TABLES["pedagio"])
    version = datetime.now(timezone.utc).isoformat()
    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "pedagio")
        rows = conn.execute(
            text(
                f"""
                SELECT ctid::text AS row_id, "Tipo", "Data", "Mes", "PLACA", "Categoria", "Custo"
                FROM {table}
                """
            )
        ).mappings().all()
        seguros = [
            dict(row)
            for row in rows
            if _normalize_tipo_value(row.get("Tipo")) in normalized_source_tipos
            and (not normalized_source_meses or str(row.get("Mes") or "").strip() in normalized_source_meses)
        ]
        seguros.sort(
            key=lambda row: (
                str(row.get("Mes") or ""),
                str(row.get("Data") or ""),
                str(row.get("PLACA") or ""),
                float(row.get("Custo") or 0),
                str(row.get("row_id") or ""),
            )
        )

        deleted = 0
        inserted = 0
        deleted_rows = []
        month_counts = {mes: 0 for mes in months}
        for row in seguros:
            result = conn.execute(
                text(
                    f"""
                    DELETE FROM {table}
                    WHERE ctid::text = :row_id
                    """
                ),
                {"row_id": row["row_id"]},
            )
            if not max(result.rowcount or 0, 0):
                continue

            deleted += 1
            deleted_rows.append(row)

        grouped_by_plate: dict[tuple[str | None, str], list[dict]] = {}
        for row in deleted_rows:
            placa = _normalize_plate_value(row.get("PLACA"))
            if pd.isna(placa):
                placa = None
            categoria = _normalize_category_value(row.get("Categoria") or "Transporte")
            key = (placa, categoria)
            grouped_by_plate.setdefault(key, []).append(row)

        repaired_groups = 0
        for (placa, categoria), plate_rows in grouped_by_plate.items():
            monthly_totals: dict[str, float] = {}
            for row in plate_rows:
                mes = str(row.get("Mes") or "").strip()
                if mes in month_counts:
                    monthly_totals[mes] = monthly_totals.get(mes, 0.0) + float(row.get("Custo") or 0.0)

            if len(monthly_totals) > 1:
                custo_base = sum(monthly_totals.values()) / len(monthly_totals)
                repaired_groups += 1
            else:
                custo_base = sum(float(row.get("Custo") or 0.0) for row in plate_rows)

            custo_mensal = custo_base
            for mes in months:
                year, month = (int(part) for part in mes.split("-"))
                conn.execute(
                    text(
                        f"""
                        INSERT INTO {table} ("PLACA", "Tipo", "Custo", "Mes", "Data", "Categoria")
                        VALUES (:placa, :tipo, :custo, :mes, :data, :categoria)
                        """
                    ),
                    {
                        "placa": placa,
                        "tipo": "Seguro",
                        "custo": custo_mensal,
                        "mes": mes,
                        "data": datetime(year, month, 1),
                        "categoria": categoria,
                    },
                )
                inserted += 1
                month_counts[mes] += 1

        _write_metadata(conn, "pedagio.version", version)
        _write_metadata(conn, "import.version", version)

    _clear_dataset_cache("pedagio")
    return {"updated": inserted, "deleted": deleted, "plates": len(grouped_by_plate), "repaired": repaired_groups, "total": len(seguros), "months": months, "month_counts": month_counts}


def replace_pedagio_seguros_por_placa(
    records: list[dict],
    start_mes: str = "2025-10",
    end_mes: str = "2026-10",
) -> dict:
    months = _month_sequence(start_mes, end_mes)
    if not months:
        raise ValueError("Período sem meses para aplicar.")

    normalized: dict[tuple[str, str], float] = {}
    for record in records or []:
        placa = _normalize_plate_value(record.get("PLACA"))
        if pd.isna(placa) or not _is_plate_or_asset_identifier(placa):
            continue
        categoria = _normalize_category_value(record.get("Categoria") or "Transporte")
        custo = float(record.get("Custo") or 0.0)
        if custo <= 0:
            continue
        key = (str(placa), categoria)
        normalized[key] = normalized.get(key, 0.0) + custo

    from sqlalchemy import text

    table = _quote_identifier(DB_TABLES["pedagio"])
    version = datetime.now(timezone.utc).isoformat()
    deleted = 0
    inserted = 0
    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "pedagio")
        rows = conn.execute(
            text(
                f"""
                SELECT ctid::text AS row_id, "Tipo", "Mes"
                FROM {table}
                """
            )
        ).mappings().all()
        for row in rows:
            if _normalize_tipo_value(row.get("Tipo")) != "Seguro":
                continue
            if str(row.get("Mes") or "").strip() not in months:
                continue
            result = conn.execute(
                text(
                    f"""
                    DELETE FROM {table}
                    WHERE ctid::text = :row_id
                    """
                ),
                {"row_id": row["row_id"]},
            )
            deleted += max(result.rowcount or 0, 0)

        for (placa, categoria), custo in normalized.items():
            for mes in months:
                year, month = (int(part) for part in mes.split("-"))
                conn.execute(
                    text(
                        f"""
                        INSERT INTO {table} ("PLACA", "Tipo", "Custo", "Mes", "Data", "Categoria")
                        VALUES (:placa, :tipo, :custo, :mes, :data, :categoria)
                        """
                    ),
                    {
                        "placa": placa,
                        "tipo": "Seguro",
                        "custo": custo,
                        "mes": mes,
                        "data": datetime(year, month, 1),
                        "categoria": categoria,
                    },
                )
                inserted += 1
        _write_metadata(conn, "pedagio.version", version)
        _write_metadata(conn, "import.version", version)

    _clear_dataset_cache("pedagio")
    return {"deleted": deleted, "inserted": inserted, "plates": len(normalized), "months": months}


def replace_pedagio_seguro_placa(
    placa: str,
    categoria: str,
    valor_total: float,
    start_date: date | datetime | str,
    end_date: date | datetime | str,
) -> dict:
    """Substitui o seguro ativo de uma placa a partir da data inicial."""
    start_value = pd.to_datetime(start_date, errors="coerce")
    end_value = pd.to_datetime(end_date, errors="coerce")
    if pd.isna(start_value) or pd.isna(end_value):
        raise ValueError("Informe datas válidas para o início e o fim do seguro.")
    start_value = start_value.date()
    end_value = end_value.date()
    if start_value > end_value:
        raise ValueError("A data inicial não pode ser posterior à data final.")

    cycle_dates = _insurance_cycle_dates(start_value, end_value)
    months = [cycle_date.strftime("%Y-%m") for cycle_date in cycle_dates]
    plate_value = _normalize_plate_value(placa)
    if pd.isna(plate_value) or not _is_plate_or_asset_identifier(plate_value):
        raise ValueError("Informe uma placa/equipamento válido.")

    category_value = _normalize_category_value(categoria or "Transporte")
    total_value = pd.to_numeric(pd.Series([valor_total]), errors="coerce").iloc[0]
    if pd.isna(total_value) or float(total_value) <= 0:
        raise ValueError("Informe um valor total de seguro maior que zero.")
    total_value = float(total_value)
    installment_values = _allocate_insurance_total(total_value, len(cycle_dates))

    from sqlalchemy import text

    table = _quote_identifier(DB_TABLES["pedagio"])
    placas_table = _quote_identifier(DB_TABLES["placas"])
    version = datetime.now(timezone.utc).isoformat()
    inserted = 0
    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "pedagio")
        result = conn.execute(
            text(
                f"""
                DELETE FROM {table}
                WHERE "PLACA" = :placa
                  AND "Tipo" = :tipo
                  AND "Mes" >= :start_mes
                """
            ),
            {
                "placa": str(plate_value),
                "tipo": "Seguro",
                "start_mes": months[0],
            },
        )
        deleted = max(result.rowcount or 0, 0)

        for cycle_date, cost_value in zip(cycle_dates, installment_values):
            mes = cycle_date.strftime("%Y-%m")
            conn.execute(
                text(
                    f"""
                    INSERT INTO {table} ("PLACA", "Tipo", "Custo", "Valor Total", "Mes", "Data", "Inicio", "Fim", "Categoria")
                    VALUES (:placa, :tipo, :custo, :valor_total, :mes, :data, :inicio, :fim, :categoria)
                    """
                ),
                {
                    "placa": str(plate_value),
                    "tipo": "Seguro",
                    "custo": cost_value,
                    "valor_total": total_value,
                    "mes": mes,
                    "data": cycle_date,
                    "inicio": start_value,
                    "fim": end_value,
                    "categoria": category_value,
                },
            )
            inserted += 1

        _ensure_dataset_table(conn, "placas")
        conn.execute(
            text(
                f"""
                INSERT INTO {placas_table} ("PLACA", "Categoria")
                VALUES (:placa, :categoria)
                ON CONFLICT ("PLACA")
                DO UPDATE SET "Categoria" = EXCLUDED."Categoria"
                WHERE {placas_table}."Categoria" IS DISTINCT FROM EXCLUDED."Categoria"
                """
            ),
            {"placa": str(plate_value), "categoria": category_value},
        )
        _write_metadata(conn, "pedagio.version", version)
        _write_metadata(conn, "placas.version", version)
        _write_metadata(conn, "import.version", version)

    _clear_dataset_cache("pedagio")
    _clear_dataset_cache("placas")
    return {
        "deleted": deleted,
        "inserted": inserted,
        "plate": str(plate_value),
        "months": months,
        "total_value": total_value,
        "installment_values": installment_values,
        "start_date": start_value,
        "end_date": end_value,
    }


def append_pedagio_ipva_period(
    placa: str,
    categoria: str,
    valor_total: float,
    start_date: date | datetime | str,
    end_date: date | datetime | str,
) -> dict:
    """Acrescenta um IPVA e divide o total pelos meses sem apagar parcelas existentes."""
    start_value = pd.to_datetime(start_date, errors="coerce")
    end_value = pd.to_datetime(end_date, errors="coerce")
    if pd.isna(start_value) or pd.isna(end_value):
        raise ValueError("Informe datas válidas para o início e o fim do IPVA.")
    start_value = start_value.date()
    end_value = end_value.date()
    if start_value > end_value:
        raise ValueError("A data inicial não pode ser posterior à data final.")

    months = _month_sequence(start_value.strftime("%Y-%m"), end_value.strftime("%Y-%m"))
    plate_value = _normalize_plate_value(placa)
    if pd.isna(plate_value) or not _is_plate_or_asset_identifier(plate_value):
        raise ValueError("Informe uma placa/equipamento válido.")
    category_value = _normalize_category_value(categoria or "Transporte")

    total_value = pd.to_numeric(pd.Series([valor_total]), errors="coerce").iloc[0]
    if pd.isna(total_value) or float(total_value) <= 0:
        raise ValueError("Informe um valor total de IPVA maior que zero.")
    total_value = float(total_value)
    installment_values = _allocate_insurance_total(total_value, len(months))

    from sqlalchemy import text

    table = _quote_identifier(DB_TABLES["pedagio"])
    placas_table = _quote_identifier(DB_TABLES["placas"])
    version = datetime.now(timezone.utc).isoformat()
    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "pedagio")
        for month_value, installment_value in zip(months, installment_values):
            year, month = (int(part) for part in month_value.split("-"))
            data_value = max(start_value, date(year, month, 1))
            conn.execute(
                text(
                    f"""
                    INSERT INTO {table}
                        ("PLACA", "Tipo", "Custo", "Valor Total", "Mes", "Data", "Inicio", "Fim", "Categoria")
                    VALUES
                        (:placa, :tipo, :custo, :valor_total, :mes, :data, :inicio, :fim, :categoria)
                    """
                ),
                {
                    "placa": str(plate_value),
                    "tipo": "IPVA",
                    "custo": installment_value,
                    "valor_total": total_value,
                    "mes": month_value,
                    "data": data_value,
                    "inicio": start_value,
                    "fim": end_value,
                    "categoria": category_value,
                },
            )

        _ensure_dataset_table(conn, "placas")
        conn.execute(
            text(
                f"""
                INSERT INTO {placas_table} ("PLACA", "Categoria")
                VALUES (:placa, :categoria)
                ON CONFLICT ("PLACA")
                DO UPDATE SET "Categoria" = EXCLUDED."Categoria"
                WHERE {placas_table}."Categoria" IS DISTINCT FROM EXCLUDED."Categoria"
                """
            ),
            {"placa": str(plate_value), "categoria": category_value},
        )
        _write_metadata(conn, "pedagio.version", version)
        _write_metadata(conn, "placas.version", version)
        _write_metadata(conn, "import.version", version)

    _clear_dataset_cache("pedagio")
    _clear_dataset_cache("placas")
    return {
        "inserted": len(months),
        "plate": str(plate_value),
        "months": months,
        "total_value": total_value,
        "installment_values": installment_values,
        "start_date": start_value,
        "end_date": end_value,
    }


def active_transport_plates_for_year(year: int) -> list[dict]:
    """Lista placas de Transporte e Vex elegíveis com atividade no ano."""
    year = int(year)
    registry = load_placas()
    category_map = {
        str(row.get("PLACA") or "").strip(): _normalize_category_value(row.get("Categoria"))
        for row in registry.to_dict("records")
        if str(row.get("PLACA") or "").strip()
    }
    active: set[str] = set()
    loaders = (
        load_rotas,
        load_peso,
        load_combustivel,
        load_manutencao,
        load_pneus,
        load_rodagem_rota,
        load_velocidade,
    )
    for loader in loaders:
        try:
            frame = loader()
        except Exception:
            continue
        if frame.empty or "PLACA" not in frame.columns:
            continue
        if "Mes" in frame.columns:
            mask = frame["Mes"].astype("string").fillna("").str.startswith(f"{year:04d}-")
        elif "Data" in frame.columns:
            mask = pd.to_datetime(frame["Data"], errors="coerce").dt.year.eq(year)
        else:
            continue
        for row in frame.loc[mask].to_dict("records"):
            plate_value = _normalize_plate_value(row.get("PLACA"))
            if pd.isna(plate_value) or not _is_plate_identifier(plate_value):
                continue
            plate_value = str(plate_value)
            if plate_value in TRACKER_EXCLUDED_PLATES:
                continue
            category = category_map.get(
                plate_value,
                _normalize_category_value(row.get("Categoria") or "Transporte"),
            )
            if category in {"Transporte", "Vex"}:
                active.add(plate_value)
    return [{"PLACA": plate, "Categoria": category_map.get(plate, "Transporte")} for plate in sorted(active)]


def replace_pedagio_rastreador_period(
    start_date: date | datetime | str,
    end_date: date | datetime | str,
    valor_mensal: float,
) -> dict:
    """Rateia o mesmo total mensal do rastreador em todos os meses do período."""
    start_value = pd.to_datetime(start_date, errors="coerce")
    end_value = pd.to_datetime(end_date, errors="coerce")
    if pd.isna(start_value) or pd.isna(end_value):
        raise ValueError("Informe datas válidas para o início e o fim do rastreador.")
    start_value = start_value.date()
    end_value = end_value.date()
    if start_value > end_value:
        raise ValueError("A data inicial não pode ser posterior à data final.")
    months = _month_sequence(start_value.strftime("%Y-%m"), end_value.strftime("%Y-%m"))

    total_value = pd.to_numeric(pd.Series([valor_mensal]), errors="coerce").iloc[0]
    if pd.isna(total_value) or float(total_value) <= 0:
        raise ValueError("Informe um valor mensal de rastreador maior que zero.")
    total_value = float(total_value)

    years = sorted({int(month[:4]) for month in months})
    plates_by_year = {year: active_transport_plates_for_year(year) for year in years}
    empty_years = [year for year, plates in plates_by_year.items() if not plates]
    if empty_years:
        years_text = ", ".join(str(year) for year in empty_years)
        raise ValueError(f"Nenhuma placa elegível em uso foi encontrada em: {years_text}.")
    allocations_by_year = {
        year: _allocate_insurance_total(total_value, len(plates))
        for year, plates in plates_by_year.items()
    }

    from sqlalchemy import text

    table = _quote_identifier(DB_TABLES["pedagio"])
    version = datetime.now(timezone.utc).isoformat()
    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "pedagio")
        result = conn.execute(
            text(
                f"""
                DELETE FROM {table}
                WHERE "Tipo" = :tipo
                  AND "Mes" >= :start_mes
                  AND "Mes" <= :end_mes
                """
            ),
            {"tipo": "Rastreador", "start_mes": months[0], "end_mes": months[-1]},
        )
        deleted = max(result.rowcount or 0, 0)

        inserted = 0
        for month_value in months:
            year, month = (int(part) for part in month_value.split("-"))
            data_value = max(start_value, date(year, month, 1))
            for plate, allocated_value in zip(plates_by_year[year], allocations_by_year[year]):
                conn.execute(
                    text(
                        f"""
                        INSERT INTO {table}
                            ("PLACA", "Tipo", "Custo", "Valor Total", "Mes", "Data", "Inicio", "Fim", "Categoria")
                        VALUES
                            (:placa, :tipo, :custo, :valor_total, :mes, :data, :inicio, :fim, :categoria)
                        """
                    ),
                    {
                        "placa": plate["PLACA"],
                        "tipo": "Rastreador",
                        "custo": allocated_value,
                        "valor_total": total_value,
                        "mes": month_value,
                        "data": data_value,
                        "inicio": start_value,
                        "fim": end_value,
                        "categoria": plate["Categoria"],
                    },
                )
                inserted += 1

        _write_metadata(conn, "pedagio.version", version)
        _write_metadata(conn, "import.version", version)

    _clear_dataset_cache("pedagio")
    return {
        "deleted": deleted,
        "inserted": inserted,
        "months": months,
        "month_count": len(months),
        "plates_by_year": plates_by_year,
        "total_value": total_value,
        "allocations_by_year": allocations_by_year,
        "start_date": start_value,
        "end_date": end_value,
    }


def replace_pedagio_rastreador_mes(reference_date: date | datetime | str, valor_mensal: float) -> dict:
    """Compatibilidade para ratear somente um mês."""
    return replace_pedagio_rastreador_period(reference_date, reference_date, valor_mensal)


def migrate_pedagio_insurance_totals(*, force: bool = False) -> dict:
    """Corrige uma vez os seguros por período que receberam o total como custo mensal."""
    global _PEDAGIO_INSURANCE_MIGRATION_READY

    with _PEDAGIO_INSURANCE_MIGRATION_LOCK:
        if _PEDAGIO_INSURANCE_MIGRATION_READY and not force:
            return {"migrated": False, "already_applied": True, "policies": 0, "deleted": 0, "inserted": 0}
        if not force and _db_metadata(PEDAGIO_INSURANCE_TOTAL_MIGRATION_KEY, False):
            _PEDAGIO_INSURANCE_MIGRATION_READY = True
            return {"migrated": False, "already_applied": True, "policies": 0, "deleted": 0, "inserted": 0}

        from sqlalchemy import text

        table = _quote_identifier(DB_TABLES["pedagio"])
        version = datetime.now(timezone.utc).isoformat()
        deleted = 0
        inserted = 0
        policy_count = 0
        with _db_engine().begin() as conn:
            _ensure_dataset_table(conn, "pedagio")
            rows = conn.execute(
                text(
                    f"""
                    SELECT ctid::text AS row_id, "PLACA", "Categoria", "Custo", "Valor Total", "Inicio", "Fim"
                    FROM {table}
                    WHERE "Tipo" = :tipo
                      AND "Inicio" IS NOT NULL
                      AND "Fim" IS NOT NULL
                    """
                ),
                {"tipo": "Seguro"},
            ).mappings().all()

            grouped: dict[tuple[str, str, date, date], list[dict]] = {}
            for raw_row in rows:
                row = dict(raw_row)
                plate_value = _normalize_plate_value(row.get("PLACA"))
                start_value = pd.to_datetime(row.get("Inicio"), errors="coerce")
                end_value = pd.to_datetime(row.get("Fim"), errors="coerce")
                if pd.isna(plate_value) or pd.isna(start_value) or pd.isna(end_value):
                    continue
                start_value = start_value.date()
                end_value = end_value.date()
                if start_value > end_value:
                    continue
                category_value = _normalize_category_value(row.get("Categoria") or "Transporte")
                grouped.setdefault((str(plate_value), category_value, start_value, end_value), []).append(row)

            for (plate_value, category_value, start_value, end_value), policy_rows in grouped.items():
                stored_totals = pd.to_numeric(
                    pd.Series([row.get("Valor Total") for row in policy_rows]), errors="coerce"
                ).dropna()
                stored_totals = stored_totals[stored_totals > 0]
                monthly_values = pd.to_numeric(
                    pd.Series([row.get("Custo") for row in policy_rows]), errors="coerce"
                ).dropna()
                monthly_values = monthly_values[monthly_values > 0]
                if not stored_totals.empty:
                    total_value = float(stored_totals.iloc[0])
                elif monthly_values.empty:
                    continue
                elif float(monthly_values.max() - monthly_values.min()) <= 0.01:
                    # A versão anterior repetia o total anual em cada mês.
                    total_value = float(monthly_values.iloc[0])
                else:
                    # Uma política já rateada mantém a soma das parcelas.
                    total_value = float(monthly_values.sum())

                cycle_dates = _insurance_cycle_dates(start_value, end_value)
                installment_values = _allocate_insurance_total(total_value, len(cycle_dates))
                for row in policy_rows:
                    result = conn.execute(
                        text(f"DELETE FROM {table} WHERE ctid::text = :row_id"),
                        {"row_id": row["row_id"]},
                    )
                    deleted += max(result.rowcount or 0, 0)

                for cycle_date, installment_value in zip(cycle_dates, installment_values):
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO {table}
                                ("PLACA", "Tipo", "Custo", "Valor Total", "Mes", "Data", "Inicio", "Fim", "Categoria")
                            VALUES
                                (:placa, :tipo, :custo, :valor_total, :mes, :data, :inicio, :fim, :categoria)
                            """
                        ),
                        {
                            "placa": plate_value,
                            "tipo": "Seguro",
                            "custo": installment_value,
                            "valor_total": total_value,
                            "mes": cycle_date.strftime("%Y-%m"),
                            "data": cycle_date,
                            "inicio": start_value,
                            "fim": end_value,
                            "categoria": category_value,
                        },
                    )
                    inserted += 1
                policy_count += 1

            migration_result = {
                "applied_at": version,
                "policies": policy_count,
                "deleted": deleted,
                "inserted": inserted,
            }
            _write_metadata(conn, PEDAGIO_INSURANCE_TOTAL_MIGRATION_KEY, migration_result)
            if policy_count:
                _write_metadata(conn, "pedagio.version", version)
                _write_metadata(conn, "import.version", version)

        _PEDAGIO_INSURANCE_MIGRATION_READY = True
        if policy_count:
            _clear_dataset_cache("pedagio")
        return {
            "migrated": True,
            "already_applied": False,
            "policies": policy_count,
            "deleted": deleted,
            "inserted": inserted,
        }


def rename_plate(old_plate, new_plate, categoria: str, diaria: float | None = None) -> str:
    old_value = _normalize_plate_value(old_plate)
    new_value = _normalize_plate_value(new_plate)
    if not _is_plate_or_asset_identifier(old_value):
        raise ValueError("Placa/equipamento original inválido.")
    if not _is_plate_or_asset_identifier(new_value):
        raise ValueError("Nova placa/equipamento inválido.")

    categoria_value = _normalize_category_value(categoria)
    version = datetime.now(timezone.utc).isoformat()

    from sqlalchemy import text

    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "placas")
        placas_table = _quote_identifier(DB_TABLES["placas"])
        if diaria is None:
            stored_daily = conn.execute(
                text(
                    f"""
                    SELECT "Diaria"
                    FROM {placas_table}
                    WHERE "PLACA" IN (:old_plate, :new_plate)
                    ORDER BY CASE WHEN "PLACA" = :old_plate THEN 0 ELSE 1 END
                    LIMIT 1
                    """
                ),
                {"old_plate": old_value, "new_plate": new_value},
            ).scalar()
            diaria_value = float(stored_daily or 0.0)
        else:
            diaria_value = max(float(diaria or 0.0), 0.0)
        for dataset in (
            "combustivel",
            "combustivel_km",
            "empilhadeira_horas",
            "manutencao",
            "pneus",
            "pedagio",
            "aluguel_veiculos",
            "peso",
            "rodagem_rota",
            "rotas",
            "velocidade",
        ):
            _ensure_dataset_table(conn, dataset)
            table = _quote_identifier(DB_TABLES[dataset])
            conn.execute(
                text(f"UPDATE {table} SET \"PLACA\" = :new_plate WHERE \"PLACA\" = :old_plate"),
                {"new_plate": new_value, "old_plate": old_value},
            )
            if "Categoria" in _DATASET_COLUMNS[dataset]:
                conn.execute(
                    text(f"UPDATE {table} SET \"Categoria\" = :categoria WHERE \"PLACA\" = :new_plate"),
                    {"new_plate": new_value, "categoria": categoria_value},
                )
            _write_metadata(conn, f"{dataset}.version", version)

        conn.execute(text(f"DELETE FROM {placas_table} WHERE \"PLACA\" IN (:old_plate, :new_plate)"), {"old_plate": old_value, "new_plate": new_value})
        conn.execute(
            text(f"INSERT INTO {placas_table} (\"PLACA\", \"Categoria\", \"Diaria\") VALUES (:placa, :categoria, :diaria)"),
            {"placa": new_value, "categoria": categoria_value, "diaria": diaria_value},
        )
        _write_metadata(conn, "placas.version", version)
        _write_metadata(conn, "import.version", version)

    _clear_dataset_cache("placas")
    return version


def _complete_pending_freighter_routes(conn, route_table: str, placas_table: str, updated_at: datetime) -> int:
    """Conclui freteiros sem KM, preservando horários já extraídos ou informados."""
    from sqlalchemy import text

    result = conn.execute(
        text(
            f"""
            WITH pending_freighters AS (
                SELECT
                    r."Rota ID",
                    COALESCE(
                        r."Saida",
                        COALESCE(r."Data", r."Previsao", r."Emissao", CURRENT_TIMESTAMP)::DATE
                            + TIME '07:00'
                    ) AS auto_saida
                FROM {route_table} AS r
                LEFT JOIN {placas_table} AS p ON p."PLACA" = r."PLACA"
                WHERE LOWER(TRIM(COALESCE(p."Categoria", r."Categoria", ''))) = 'freteiro'
                  AND (
                      r."Saida" IS NULL
                      OR r."Retorno" IS NULL
                      OR COALESCE(r."Status", '') <> 'Concluída'
                  )
            )
            UPDATE {route_table} AS r
            SET "Saida" = pending.auto_saida,
                "Retorno" = COALESCE(r."Retorno", pending.auto_saida + INTERVAL '10 hours'),
                "Jornadas" = NULL,
                "Horas Operacao" = GREATEST(
                    EXTRACT(EPOCH FROM (
                        COALESCE(r."Retorno", pending.auto_saida + INTERVAL '10 hours') - pending.auto_saida
                    )) / 3600.0,
                    0
                ),
                "KM Rodados" = NULL,
                "Categoria" = 'Freteiro',
                "Status" = 'Concluída',
                "Atualizado Em" = :updated_at
            FROM pending_freighters AS pending
            WHERE r."Rota ID" = pending."Rota ID"
            """
        ),
        {"updated_at": updated_at},
    )
    return int(result.rowcount or 0)


def auto_complete_freighter_routes() -> dict:
    """Conclui automaticamente todas as rotas pendentes de placas Freteiro."""
    updated_at = datetime.now(timezone.utc)
    version = updated_at.isoformat()
    route_table = _quote_identifier(DB_TABLES["rotas"])
    placas_table = _quote_identifier(DB_TABLES["placas"])
    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "rotas")
        _ensure_dataset_table(conn, "placas")
        updated = _complete_pending_freighter_routes(conn, route_table, placas_table, updated_at)
        if updated:
            _write_metadata(conn, "rotas.version", version)
            _write_metadata(conn, "import.version", version)

    if updated:
        _clear_dataset_cache("rotas")
    return {"updated": updated, "version": version}


def import_route_manifests(
    routes: list[dict],
    deliveries: list[dict],
    *,
    progress_callback: ImportProgressCallback | None = None,
) -> dict:
    """Importa manifestos sem tocar nas tabelas de peso ou de rodagem legadas."""
    if not routes:
        raise ValueError("Nenhuma rota valida foi encontrada nos PDFs.")

    from sqlalchemy import text

    prepared_routes = []
    prepared_deliveries = []
    total_to_prepare = len(routes) + len(deliveries)
    _report_import_progress(progress_callback, 0, total_to_prepare, "Preparando rotas e entregas", start=0.0, end=0.12)
    for row in routes:
        prepared_routes.append(_prepare_insert_row("rotas", row))
        _report_import_progress(
            progress_callback, len(prepared_routes), total_to_prepare, "Preparando rotas e entregas", start=0.0, end=0.12
        )
    for row in deliveries:
        prepared_deliveries.append(_prepare_insert_row("rota_entregas", row))
        _report_import_progress(
            progress_callback,
            len(prepared_routes) + len(prepared_deliveries),
            total_to_prepare,
            "Preparando rotas e entregas",
            start=0.0,
            end=0.12,
        )
    route_ids = [str(row.get("Rota ID") or "").strip() for row in prepared_routes]
    if any(not route_id for route_id in route_ids):
        raise ValueError("Uma das rotas nao possui identificador.")

    route_table = _quote_identifier(DB_TABLES["rotas"])
    delivery_table = _quote_identifier(DB_TABLES["rota_entregas"])
    route_columns = _ROTAS_COLUMNS
    delivery_columns = _ROTA_ENTREGAS_COLUMNS
    imported_at = datetime.now(timezone.utc)
    version = imported_at.isoformat()

    extracted_columns = [
        column
        for column in route_columns
        if column not in {
            "Rota ID", "Saida", "Retorno", "Jornadas", "Horas Operacao",
            "KM Rodados", "Status", "Observacao",
        }
    ]
    update_parts = [
        f"{_quote_identifier(column)} = EXCLUDED.{_quote_identifier(column)}"
        for column in extracted_columns
    ]
    update_parts.extend(
        [
            f'"Saida" = COALESCE({route_table}."Saida", EXCLUDED."Saida")',
            f'"Retorno" = COALESCE({route_table}."Retorno", EXCLUDED."Retorno")',
            f'"Jornadas" = COALESCE({route_table}."Jornadas", EXCLUDED."Jornadas")',
            f'"Horas Operacao" = COALESCE({route_table}."Horas Operacao", EXCLUDED."Horas Operacao")',
            f'"KM Rodados" = COALESCE({route_table}."KM Rodados", EXCLUDED."KM Rodados")',
            f'"Observacao" = COALESCE(NULLIF({route_table}."Observacao", \'\'), EXCLUDED."Observacao")',
            (
                f'"Status" = CASE WHEN {route_table}."Saida" IS NOT NULL '
                f'AND {route_table}."Retorno" IS NOT NULL '
                f'AND (LOWER(COALESCE({route_table}."Categoria", \'\')) = \'freteiro\' OR '
                f'COALESCE(NULLIF({route_table}."KM Rodados"::TEXT, \'\'), \'0\')::DOUBLE PRECISION > 0) '
                f'THEN \'Concluída\' ELSE EXCLUDED."Status" END'
            ),
        ]
    )

    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "rotas")
        _ensure_dataset_table(conn, "rota_entregas")
        _ensure_dataset_table(conn, "placas")

        route_column_sql = ", ".join(_quote_identifier(column) for column in route_columns)
        route_value_refs = ", ".join(f":route_{index}" for index in range(len(route_columns)))
        route_sql = text(
            f"INSERT INTO {route_table} ({route_column_sql}) VALUES ({route_value_refs}) "
            f'ON CONFLICT ("Rota ID") DO UPDATE SET {", ".join(update_parts)}'
        )
        for row_index, row in enumerate(prepared_routes, start=1):
            params = {f"route_{index}": row.get(column) for index, column in enumerate(route_columns)}
            conn.execute(route_sql, params)
            if row.get("PLACA") and row.get("Categoria"):
                placas_table = _quote_identifier(DB_TABLES["placas"])
                conn.execute(
                    text(
                        f'INSERT INTO {placas_table} ("PLACA", "Categoria") '
                        f'VALUES (:placa, :categoria) ON CONFLICT ("PLACA") '
                        f'DO UPDATE SET "Categoria" = EXCLUDED."Categoria"'
                    ),
                    {"placa": row["PLACA"], "categoria": row["Categoria"]},
                )
            _report_import_progress(
                progress_callback, row_index, len(prepared_routes), "Gravando manifestos de rota", start=0.12, end=0.42
            )

        auto_completed_freighters = _complete_pending_freighter_routes(
            conn,
            route_table,
            _quote_identifier(DB_TABLES["placas"]),
            imported_at,
        )

        conn.execute(
            text(f'DELETE FROM {delivery_table} WHERE "Rota ID" = ANY(:route_ids)'),
            {"route_ids": route_ids},
        )
        _report_import_progress(progress_callback, 1, 1, "Atualizando entregas das rotas", start=0.42, end=0.48)
        if prepared_deliveries:
            delivery_column_sql = ", ".join(_quote_identifier(column) for column in delivery_columns)
            delivery_value_refs = ", ".join(f":delivery_{index}" for index in range(len(delivery_columns)))
            delivery_sql = text(
                f"INSERT INTO {delivery_table} ({delivery_column_sql}) VALUES ({delivery_value_refs}) "
                f'ON CONFLICT ("Entrega ID") DO UPDATE SET '
                + ", ".join(
                    f"{_quote_identifier(column)} = EXCLUDED.{_quote_identifier(column)}"
                    for column in delivery_columns
                    if column != "Entrega ID"
                )
            )
            for row_index, row in enumerate(prepared_deliveries, start=1):
                params = {f"delivery_{index}": row.get(column) for index, column in enumerate(delivery_columns)}
                conn.execute(delivery_sql, params)
                _report_import_progress(
                    progress_callback,
                    row_index,
                    len(prepared_deliveries),
                    "Gravando entregas no banco de dados",
                    start=0.48,
                    end=0.96,
                )

        for dataset in ("rotas", "rota_entregas", "placas"):
            _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, "import.version", version)

    _report_import_progress(progress_callback, 1, 1, "Atualizando os dashboards", start=0.96, end=1.0)

    for dataset in ("rotas", "rota_entregas", "placas"):
        _clear_dataset_cache(dataset)
    return {
        "rotas": len(prepared_routes),
        "entregas": len(prepared_deliveries),
        "rota_ids": route_ids,
        "freteiros_concluidos": auto_completed_freighters,
        "version": version,
    }


def _prepare_route_journeys(
    journeys: list[dict] | None,
    fallback_start: pd.Timestamp,
    fallback_end: pd.Timestamp,
) -> tuple[str | None, float, pd.Timestamp, pd.Timestamp, int]:
    if not journeys:
        hours = max((fallback_end - fallback_start).total_seconds() / 3600.0, 0.0)
        days = max((fallback_end.date() - fallback_start.date()).days + 1, 1)
        return None, hours, fallback_start, fallback_end, days

    normalized: list[dict] = []
    previous_stop: pd.Timestamp | None = None
    total_hours = 0.0
    for index, journey in enumerate(journeys, start=1):
        start = pd.to_datetime(journey.get("saida"), errors="coerce")
        stop = pd.to_datetime(journey.get("parada"), errors="coerce")
        if pd.isna(start) or pd.isna(stop):
            raise ValueError(f"Informe a saida e a parada do dia {index}.")
        if start.date() != stop.date():
            raise ValueError(f"A saida e a parada do dia {index} devem estar na mesma data.")
        if stop <= start:
            raise ValueError(f"No dia {index}, a parada deve ser posterior a saida.")
        if previous_stop is not None and start <= previous_stop:
            raise ValueError(f"A saida do dia {index} deve ser posterior a parada do dia anterior.")
        hours = (stop - start).total_seconds() / 3600.0
        total_hours += hours
        normalized.append(
            {
                "data": start.date().isoformat(),
                "saida": start.isoformat(),
                "parada": stop.isoformat(),
                "horas": round(hours, 4),
            }
        )
        previous_stop = stop

    first_start = pd.to_datetime(normalized[0]["saida"])
    last_stop = pd.to_datetime(normalized[-1]["parada"])
    return json.dumps(normalized, ensure_ascii=False), total_hours, first_start, last_stop, len(normalized)


def update_route_operation(
    route_id: str,
    *,
    saida,
    retorno,
    km_rodados: float | None,
    placa: str,
    motorista: str,
    ajudante: str = "",
    observacao: str = "",
    jornadas: list[dict] | None = None,
) -> dict:
    route_id = str(route_id or "").strip()
    if not route_id:
        raise ValueError("Selecione uma rota.")
    saida_dt = pd.to_datetime(saida, errors="coerce")
    retorno_dt = pd.to_datetime(retorno, errors="coerce")
    if pd.isna(saida_dt) or pd.isna(retorno_dt):
        raise ValueError("Informe a saida e o retorno da rota.")
    if retorno_dt <= saida_dt:
        raise ValueError("O retorno deve ser posterior a saida.")
    journeys_json, operation_hours, saida_dt, retorno_dt, operation_days = _prepare_route_journeys(
        jornadas,
        saida_dt,
        retorno_dt,
    )
    km_value = pd.to_numeric(pd.Series([km_rodados]), errors="coerce").iloc[0]
    km_value = float(km_value) if pd.notna(km_value) and float(km_value) > 0 else None
    plate_value = _normalize_plate_value(placa)
    if not _is_plate_or_asset_identifier(plate_value):
        raise ValueError("Informe uma placa valida.")
    driver_value = _canonical_collaborator_name(motorista)
    if not driver_value:
        raise ValueError("Informe o motorista.")
    helper_value = _canonical_collaborator_name(ajudante) or None

    from sqlalchemy import text

    selected_updated_at = datetime.now(timezone.utc)
    propagated_updated_at = selected_updated_at - timedelta(microseconds=1)
    version = selected_updated_at.isoformat()
    route_table = _quote_identifier(DB_TABLES["rotas"])
    with _db_engine().begin() as conn:
        # A tela ja carregou estes datasets e, portanto, garantiu o schema.
        # Repetir dezenas de ALTER TABLE IF NOT EXISTS a cada clique deixava a
        # gravacao perceptivelmente lenta no Neon.
        placas_table = _quote_identifier(DB_TABLES["placas"])
        category = conn.execute(
            text(
                f"""
                SELECT COALESCE(p."Categoria", r."Categoria", 'Transporte')
                FROM {route_table} AS r
                LEFT JOIN {placas_table} AS p ON p."PLACA" = :placa
                WHERE r."Rota ID" = :route_id
                """
            ),
            {"placa": plate_value, "route_id": route_id},
        ).scalar()
        if category is None:
            raise ValueError("Rota nao encontrada.")
        category = _normalize_category_value(category)
        is_freighter = category == "Freteiro"
        if not is_freighter and km_value is None:
            raise ValueError("Informe uma quilometragem maior que zero. Para freteiros, o KM nao e obrigatorio.")

        route_date = conn.execute(
            text(
                f"""
                SELECT DATE(COALESCE("Data", "Previsao", :saida))
                FROM {route_table}
                WHERE "Rota ID" = :route_id
                """
            ),
            {"saida": saida_dt.to_pydatetime(), "route_id": route_id},
        ).scalar()
        if route_date is None:
            raise ValueError("Rota nao encontrada.")

        grouped_route_ids = list(
            conn.execute(
                text(
                    f"""
                    SELECT "Rota ID"
                    FROM {route_table}
                    WHERE UPPER(TRIM(COALESCE("PLACA", ''))) = :placa
                      AND DATE(COALESCE("Data", "Previsao")) = :route_date
                    ORDER BY "Rota ID"
                    """
                ),
                {"placa": plate_value, "route_date": route_date},
            ).scalars()
        )
        grouped_route_ids = [str(value) for value in grouped_route_ids if str(value or "").strip()]
        if route_id not in grouped_route_ids:
            grouped_route_ids.append(route_id)
        route_count = len(grouped_route_ids)
        km_per_route = None if is_freighter else float(km_value) / route_count
        group_params = {f"group_route_{index}": value for index, value in enumerate(grouped_route_ids)}
        group_placeholders = ", ".join(f":{name}" for name in group_params)

        result = conn.execute(
            text(
                f"""
                UPDATE {route_table}
                SET "Saida" = :saida,
                    "Retorno" = :retorno,
                    "Jornadas" = :jornadas,
                    "Horas Operacao" = :horas_operacao,
                    "KM Rodados" = :km,
                    "PLACA" = :placa,
                    "Categoria" = :categoria,
                    "Motorista" = CASE
                        WHEN "Rota ID" = :selected_route_id THEN :motorista
                        ELSE "Motorista"
                    END,
                    "Ajudante" = CASE
                        WHEN "Rota ID" = :selected_route_id THEN :ajudante
                        ELSE "Ajudante"
                    END,
                    "Observacao" = CASE
                        WHEN "Rota ID" = :selected_route_id THEN :observacao
                        ELSE "Observacao"
                    END,
                    "Status" = 'Concluída',
                    "Atualizado Em" = CASE
                        WHEN "Rota ID" = :selected_route_id THEN :selected_updated_at
                        ELSE :propagated_updated_at
                    END,
                    "Data" = COALESCE("Data", :saida),
                    "Mes" = TO_CHAR(COALESCE("Data", :saida), 'YYYY-MM')
                WHERE "Rota ID" IN ({group_placeholders})
                """
            ),
            {
                "saida": saida_dt.to_pydatetime(),
                "retorno": retorno_dt.to_pydatetime(),
                "jornadas": journeys_json,
                "horas_operacao": operation_hours,
                "km": km_per_route,
                "placa": plate_value,
                "categoria": category,
                "motorista": driver_value,
                "ajudante": helper_value,
                "observacao": str(observacao or "").strip() or None,
                "selected_route_id": route_id,
                "selected_updated_at": selected_updated_at,
                "propagated_updated_at": propagated_updated_at,
                **group_params,
            },
        )
        if not (result.rowcount or 0):
            raise ValueError("Rota nao encontrada.")

        conn.execute(
            text(
                f'INSERT INTO {placas_table} ("PLACA", "Categoria") VALUES (:placa, :categoria) '
                f'ON CONFLICT ("PLACA") DO UPDATE SET "Categoria" = EXCLUDED."Categoria"'
            ),
            {"placa": plate_value, "categoria": category},
        )
        # Somente as rotas mudaram nesta operacao. A placa/categoria gravada
        # acima e idempotente e ja fazia parte das opcoes carregadas pela tela.
        _write_metadata(conn, "rotas.version", version)

    _clear_dataset_cache("rotas")
    return {
        "version": version,
        "updated": route_count,
        "route_ids": grouped_route_ids,
        "route_date": str(route_date),
        "km_total": None if km_value is None else float(km_value),
        "km_per_route": None if km_per_route is None else float(km_per_route),
        "horas_operacao": operation_hours,
        "tempo_viagem_horas": max((retorno_dt - saida_dt).total_seconds() / 3600.0, 0.0),
        "dias_operacao": operation_days,
    }


def import_route_tracker_operations(
    operations: list[dict],
    *,
    progress_callback: ImportProgressCallback | None = None,
) -> dict:
    """Conclui somente rotas ainda pendentes usando ciclos apurados no rastreador."""
    if not operations:
        raise ValueError("Nenhuma rota pendente foi conciliada com o relatório do rastreador.")

    from sqlalchemy import text

    route_table = _quote_identifier(DB_TABLES["rotas"])
    updated_at = datetime.now(timezone.utc)
    version = updated_at.isoformat()
    updated = 0
    ignored = 0
    total_km = 0.0
    processed_ids: set[str] = set()

    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "rotas")
        _report_import_progress(progress_callback, 0, len(operations), "Conciliando ciclos do rastreador", start=0.0, end=0.95)
        for operation_index, operation in enumerate(operations, start=1):
            requested_ids = [
                str(value or "").strip()
                for value in operation.get("route_ids", [])
                if str(value or "").strip() and str(value or "").strip() not in processed_ids
            ]
            if not requested_ids:
                continue
            plate = _normalize_plate_value(operation.get("placa"))
            if not _is_plate_or_asset_identifier(plate):
                raise ValueError("O relatório possui uma placa inválida.")
            stored = list(
                conn.execute(
                    text(
                        f"""
                        SELECT "Rota ID", "Status", "PLACA"
                        FROM {route_table}
                        WHERE "Rota ID" = ANY(:route_ids)
                        """
                    ),
                    {"route_ids": requested_ids},
                ).mappings()
            )
            pending_ids = []
            for row in stored:
                stored_plate = _normalize_plate_value(row.get("PLACA"))
                if (
                    str(row.get("Status") or "").strip().casefold() == "pendente"
                    and not pd.isna(stored_plate)
                    and str(stored_plate) == str(plate)
                ):
                    pending_ids.append(str(row["Rota ID"]))
            ignored += max(len(requested_ids) - len(pending_ids), 0)
            if not pending_ids:
                continue

            start = pd.to_datetime(operation.get("saida"), errors="coerce")
            stop = pd.to_datetime(operation.get("retorno"), errors="coerce")
            if pd.isna(start) or pd.isna(stop) or stop <= start:
                raise ValueError("O rastreador gerou uma saída ou retorno inválido.")
            journeys_json, operation_hours, start, stop, _operation_days = _prepare_route_journeys(
                operation.get("jornadas"), start, stop
            )
            km_total = pd.to_numeric(pd.Series([operation.get("km_total")]), errors="coerce").iloc[0]
            if pd.isna(km_total) or float(km_total) <= 0:
                raise ValueError("O ciclo do rastreador precisa possuir KM maior que zero.")
            km_per_route = float(km_total) / len(pending_ids)
            file_name = str(operation.get("arquivo") or "relatório do rastreador").strip()
            note = f"Dados operacionais importados do rastreador ({file_name})."

            result = conn.execute(
                text(
                    f"""
                    UPDATE {route_table}
                    SET "Saida" = :saida,
                        "Retorno" = :retorno,
                        "Jornadas" = :jornadas,
                        "Horas Operacao" = :horas_operacao,
                        "KM Rodados" = :km,
                        "Status" = 'Concluída',
                        "Atualizado Em" = :updated_at,
                        "Observacao" = CASE
                            WHEN NULLIF(TRIM(COALESCE("Observacao", '')), '') IS NULL THEN :note
                            ELSE "Observacao" || CHR(10) || :note
                        END
                    WHERE "Rota ID" = ANY(:route_ids)
                      AND LOWER(TRIM(COALESCE("Status", ''))) = 'pendente'
                    """
                ),
                {
                    "saida": start.to_pydatetime(),
                    "retorno": stop.to_pydatetime(),
                    "jornadas": journeys_json,
                    "horas_operacao": operation_hours,
                    "km": km_per_route,
                    "updated_at": updated_at,
                    "note": note,
                    "route_ids": pending_ids,
                },
            )
            changed = int(result.rowcount or 0)
            updated += changed
            total_km += km_per_route * changed
            processed_ids.update(pending_ids)
            _report_import_progress(
                progress_callback,
                operation_index,
                len(operations),
                "Preenchendo rotas pendentes",
                start=0.0,
                end=0.95,
            )

        if updated:
            _write_metadata(conn, "rotas.version", version)
            _write_metadata(conn, "import.version", version)

    _report_import_progress(progress_callback, 1, 1, "Atualizando os dashboards", start=0.95, end=1.0)

    if updated:
        _clear_dataset_cache("rotas")
    return {
        "updated": updated,
        "ignored": ignored,
        "km_total": round(total_km, 3),
        "version": version,
    }


def update_route_history_rows(rows: list[dict]) -> dict:
    """Atualiza os campos operacionais editados na planilha de historico."""
    if not rows:
        return {"updated": 0}

    from sqlalchemy import text

    def optional_datetime(value, field: str):
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass
        parsed = pd.to_datetime(value, errors="coerce")
        if pd.isna(parsed):
            raise ValueError(f"Data/hora invalida em {field}.")
        return parsed.to_pydatetime()

    version = datetime.now(timezone.utc).isoformat()
    route_table = _quote_identifier(DB_TABLES["rotas"])
    placas_table = _quote_identifier(DB_TABLES["placas"])
    updated = 0

    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "rotas")
        _ensure_dataset_table(conn, "placas")
        for row in rows:
            route_id = str(row.get("Rota ID") or "").strip()
            if not route_id:
                raise ValueError("Uma linha do historico esta sem identificador de rota.")
            plate_value = _normalize_plate_value(row.get("PLACA"))
            if not _is_plate_or_asset_identifier(plate_value):
                raise ValueError(f"Placa invalida na rota {route_id}.")
            driver_value = _canonical_collaborator_name(row.get("Motorista"))
            if not driver_value:
                raise ValueError(f"Informe o motorista da rota {route_id}.")
            helper_value = _canonical_collaborator_name(row.get("Ajudante")) or None

            saida_dt = optional_datetime(row.get("Saida"), "Saida")
            retorno_dt = optional_datetime(row.get("Retorno"), "Retorno")
            if saida_dt and retorno_dt and retorno_dt <= saida_dt:
                raise ValueError(f"O retorno deve ser posterior a saida na rota {route_id}.")
            km_numeric = pd.to_numeric(pd.Series([row.get("KM Rodados")]), errors="coerce").iloc[0]
            km_value = float(km_numeric) if pd.notna(km_numeric) and float(km_numeric) > 0 else None
            observation_value = row.get("Observacao")
            try:
                observation_empty = pd.isna(observation_value)
            except (TypeError, ValueError):
                observation_empty = False
            observation = None if observation_empty else str(observation_value or "").strip() or None

            category = conn.execute(
                text(
                    f"""
                    SELECT COALESCE(p."Categoria", r."Categoria", 'Transporte')
                    FROM {route_table} AS r
                    LEFT JOIN {placas_table} AS p ON p."PLACA" = :placa
                    WHERE r."Rota ID" = :route_id
                    """
                ),
                {"placa": plate_value, "route_id": route_id},
            ).scalar()
            if category is None:
                raise ValueError(f"Rota nao encontrada: {route_id}.")
            category = _normalize_category_value(category)
            is_freighter = category == "Freteiro"
            completed = bool(saida_dt and retorno_dt and (is_freighter or km_value is not None))
            status = "Concluída" if completed else "Pendente"

            result = conn.execute(
                text(
                    f"""
                    UPDATE {route_table}
                    SET "PLACA" = :placa,
                        "Categoria" = :categoria,
                        "Motorista" = :motorista,
                        "Ajudante" = :ajudante,
                        "Jornadas" = CASE
                            WHEN "Saida" IS DISTINCT FROM :saida OR "Retorno" IS DISTINCT FROM :retorno
                                THEN NULL
                            ELSE "Jornadas"
                        END,
                        "Horas Operacao" = CASE
                            WHEN "Saida" IS DISTINCT FROM :saida OR "Retorno" IS DISTINCT FROM :retorno
                                THEN CASE
                                    WHEN :saida IS NOT NULL AND :retorno IS NOT NULL
                                        THEN GREATEST(EXTRACT(EPOCH FROM (:retorno - :saida)) / 3600.0, 0)
                                    ELSE NULL
                                END
                            ELSE "Horas Operacao"
                        END,
                        "Saida" = :saida,
                        "Retorno" = :retorno,
                        "KM Rodados" = :km,
                        "Observacao" = :observacao,
                        "Status" = :status,
                        "Atualizado Em" = :updated_at
                    WHERE "Rota ID" = :route_id
                    """
                ),
                {
                    "placa": plate_value,
                    "categoria": category,
                    "motorista": driver_value,
                    "ajudante": helper_value,
                    "saida": saida_dt,
                    "retorno": retorno_dt,
                    "km": km_value,
                    "observacao": observation,
                    "status": status,
                    "updated_at": datetime.now(timezone.utc),
                    "route_id": route_id,
                },
            )
            if not (result.rowcount or 0):
                raise ValueError(f"Rota nao encontrada: {route_id}.")
            updated += 1
            conn.execute(
                text(
                    f'INSERT INTO {placas_table} ("PLACA", "Categoria") VALUES (:placa, :categoria) '
                    f'ON CONFLICT ("PLACA") DO UPDATE SET "Categoria" = EXCLUDED."Categoria"'
                ),
                {"placa": plate_value, "categoria": category},
            )

        if updated:
            for dataset in ("rotas", "placas"):
                _write_metadata(conn, f"{dataset}.version", version)
            _write_metadata(conn, "import.version", version)

    if updated:
        _clear_dataset_cache("rotas")
        _clear_dataset_cache("placas")
    return {"updated": updated, "version": version}


def update_route_collaborators(
    rows: list[dict],
    *,
    progress_callback: ImportProgressCallback | None = None,
) -> dict:
    """Atualiza somente motorista e ajudante de rotas já existentes."""
    if not rows:
        return {"updated": 0, "route_ids": []}

    from sqlalchemy import text

    version = datetime.now(timezone.utc).isoformat()
    route_table = _quote_identifier(DB_TABLES["rotas"])
    updated_ids: list[str] = []
    with _db_engine().begin() as conn:
        _ensure_dataset_table(conn, "rotas")
        _report_import_progress(progress_callback, 0, len(rows), "Preparando colaboradores", start=0.0, end=0.95)
        for row_index, row in enumerate(rows, start=1):
            route_id = str(row.get("Rota ID") or "").strip()
            if not route_id or route_id in updated_ids:
                continue
            driver = _canonical_collaborator_name(row.get("Motorista")) or None
            helper = _canonical_collaborator_name(row.get("Ajudante")) or None
            if not driver and not helper:
                continue
            result = conn.execute(
                text(
                    f"""
                    UPDATE {route_table}
                    SET "Motorista" = COALESCE(:motorista, "Motorista"),
                        "Ajudante" = COALESCE(:ajudante, "Ajudante"),
                        "Atualizado Em" = :updated_at
                    WHERE "Rota ID" = :route_id
                    """
                ),
                {
                    "motorista": driver,
                    "ajudante": helper,
                    "updated_at": datetime.now(timezone.utc),
                    "route_id": route_id,
                },
            )
            if result.rowcount:
                updated_ids.append(route_id)
            _report_import_progress(
                progress_callback,
                row_index,
                len(rows),
                "Atualizando motorista e ajudante",
                start=0.0,
                end=0.95,
            )
        if updated_ids:
            _write_metadata(conn, "rotas.version", version)
            _write_metadata(conn, "import.version", version)

    _report_import_progress(progress_callback, 1, 1, "Atualizando os dashboards", start=0.95, end=1.0)

    if updated_ids:
        _clear_dataset_cache("rotas")
    return {"updated": len(updated_ids), "route_ids": updated_ids, "version": version}


def merge_collaborator_names_bulk(source_names: Iterable[str], canonical_name: str) -> dict:
    """Substitui vários nomes duplicados pelo mesmo nome canônico em uma transação."""
    if isinstance(source_names, str):
        source_names = [source_names]
    sources = list(
        dict.fromkeys(
            re.sub(r"\s+", " ", str(source or "")).strip().upper()
            for source in source_names
            if re.sub(r"\s+", " ", str(source or "")).strip()
        )
    )
    target = re.sub(r"\s+", " ", str(canonical_name or "")).strip().upper()
    if not sources or not target:
        raise ValueError("Selecione ao menos um nome duplicado e o nome correto.")
    if target.casefold() in {source.casefold() for source in sources}:
        raise ValueError("O nome correto não pode estar entre os nomes que serão removidos.")

    from sqlalchemy import text

    aliases = _collaborator_aliases()
    target = _canonical_collaborator_name(target, aliases)
    source_keys = {_collaborator_name_key(source) for source in sources}
    if _collaborator_name_key(target) in source_keys:
        raise ValueError("O nome correto resolve para um dos nomes que serão removidos.")
    for source_key in source_keys:
        for alias, value in list(aliases.items()):
            if _collaborator_name_key(value) == source_key:
                aliases[alias] = target
        aliases[source_key] = target

    version = datetime.now(timezone.utc).isoformat()
    changes: dict[str, int] = {}
    specifications = {
        "rotas": ("Motorista", "Ajudante"),
        "hoteis": ("Motorista", "Ajudante"),
        "velocidade": ("Motorista",),
    }
    with _db_engine().begin() as conn:
        for dataset, columns in specifications.items():
            _ensure_dataset_table(conn, dataset)
            table = _quote_identifier(DB_TABLES[dataset])
            dataset_total = 0
            for column in columns:
                updated_at_sql = ', "Atualizado Em" = :updated_at' if dataset in {"rotas", "hoteis"} else ""
                source_params = {f"source_{index}": source for index, source in enumerate(sources)}
                source_placeholders = ", ".join(f":{name}" for name in source_params)
                update_params = {**source_params, "target": target}
                if updated_at_sql:
                    update_params["updated_at"] = datetime.now(timezone.utc)
                result = conn.execute(
                    text(
                        f"UPDATE {table} SET {_quote_identifier(column)} = :target{updated_at_sql} "
                        f"WHERE UPPER(BTRIM(COALESCE({_quote_identifier(column)}, ''))) IN "
                        f"({source_placeholders})"
                    ),
                    update_params,
                )
                changed = max(int(result.rowcount or 0), 0)
                changes[f"{dataset}.{column}"] = changed
                dataset_total += changed
            if dataset_total:
                _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, COLLABORATOR_ALIASES_METADATA_KEY, aliases)
        _write_metadata(conn, "import.version", version)

    for dataset in specifications:
        _clear_dataset_cache(dataset)
    return {
        "sources": sources,
        "source": sources[0] if len(sources) == 1 else "",
        "canonical": target,
        "updated_fields": sum(changes.values()),
        "changes": changes,
        "version": version,
    }


def merge_collaborator_names(source_name: str, canonical_name: str) -> dict:
    """Compatibilidade: unifica um único nome usando a operação em lote."""
    return merge_collaborator_names_bulk([source_name], canonical_name)


def collaborator_name_summary() -> list[dict]:
    """Lista nomes usados e a quantidade de ocorrências nos cadastros relacionados."""
    counts: dict[str, Counter] = defaultdict(Counter)
    sources = (
        (load_rotas(), (("Motorista", "Rotas como motorista"), ("Ajudante", "Rotas como ajudante"))),
        (load_hoteis(), (("Motorista", "Hotéis como motorista"), ("Ajudante", "Hotéis como ajudante"))),
        (load_velocidade(), (("Motorista", "Registros de velocidade"),)),
    )
    for frame, columns in sources:
        if frame is None or frame.empty:
            continue
        for column, label in columns:
            if column not in frame.columns:
                continue
            for raw_name in frame[column].astype("string").fillna(""):
                name = re.sub(r"\s+", " ", str(raw_name or "")).strip().upper()
                if name and name != "<NA>":
                    counts[name][label] += 1

    rows: list[dict] = []
    for name, values in counts.items():
        row = {
            "Nome": name,
            "Rotas como motorista": int(values["Rotas como motorista"]),
            "Rotas como ajudante": int(values["Rotas como ajudante"]),
            "Hotéis como motorista": int(values["Hotéis como motorista"]),
            "Hotéis como ajudante": int(values["Hotéis como ajudante"]),
            "Registros de velocidade": int(values["Registros de velocidade"]),
        }
        row["Total de ocorrências"] = sum(value for key, value in row.items() if key != "Nome")
        rows.append(row)
    return sorted(rows, key=lambda row: (-int(row["Total de ocorrências"]), str(row["Nome"])))


def merge_route_names_bulk(source_names: Iterable[str], canonical_name: str) -> dict:
    """Substitui várias descrições de rota por uma rota canônica em todos os cadastros."""
    if isinstance(source_names, str):
        source_names = [source_names]
    sources = list(
        dict.fromkeys(
            re.sub(r"\s+", " ", str(source or "")).strip().upper()
            for source in source_names
            if re.sub(r"\s+", " ", str(source or "")).strip()
        )
    )
    target = re.sub(r"\s+", " ", str(canonical_name or "")).strip().upper()
    if not sources or not target:
        raise ValueError("Selecione ao menos uma rota duplicada e a rota correta.")
    if target.casefold() in {source.casefold() for source in sources}:
        raise ValueError("A rota correta não pode estar entre as rotas que serão removidas.")

    from sqlalchemy import text

    aliases = _route_aliases()
    source_keys = {_route_name_key(source) for source in sources}
    for source_key in source_keys:
        for alias, value in list(aliases.items()):
            if _route_name_key(value) == source_key:
                aliases[alias] = target
        aliases[source_key] = target

    version = datetime.now(timezone.utc).isoformat()
    changes: dict[str, int] = {}
    specifications = ("rotas", "peso", "rodagem_rota", "velocidade")
    with _db_engine().begin() as conn:
        for dataset in specifications:
            _ensure_dataset_table(conn, dataset)
            table = _quote_identifier(DB_TABLES[dataset])
            updated_at_sql = ', "Atualizado Em" = :updated_at' if dataset == "rotas" else ""
            source_params = {f"source_{index}": source for index, source in enumerate(sources)}
            source_placeholders = ", ".join(f":{name}" for name in source_params)
            update_params = {**source_params, "target": target}
            if updated_at_sql:
                update_params["updated_at"] = datetime.now(timezone.utc)
            result = conn.execute(
                text(
                    f'UPDATE {table} SET "Rota" = :target{updated_at_sql} '
                    f'WHERE UPPER(BTRIM(COALESCE("Rota", \'\'))) IN ({source_placeholders})'
                ),
                update_params,
            )
            changed = max(int(result.rowcount or 0), 0)
            changes[dataset] = changed
            if changed:
                _write_metadata(conn, f"{dataset}.version", version)
        _write_metadata(conn, ROUTE_ALIASES_METADATA_KEY, aliases)
        _write_metadata(conn, "import.version", version)

    for dataset in specifications:
        _clear_dataset_cache(dataset)
    return {
        "sources": sources,
        "canonical": target,
        "updated_records": sum(changes.values()),
        "changes": changes,
        "version": version,
    }


def route_name_summary() -> list[dict]:
    """Lista somente descrições presentes em rotas concluídas e suas ocorrências."""
    counts: dict[str, Counter] = defaultdict(Counter)
    completed_routes = _completed_route_rows(load_rotas())
    if completed_routes.empty or "Rota" not in completed_routes.columns:
        return []
    completed_names = {
        re.sub(r"\s+", " ", str(value or "")).strip().upper()
        for value in completed_routes["Rota"].astype("string").fillna("")
        if re.sub(r"\s+", " ", str(value or "")).strip().upper() not in {"", "<NA>"}
    }
    sources = (
        (completed_routes, "Rotas concluídas"),
        (load_peso(), "Registros de peso"),
        (load_rodagem_rota(), "Registros de KM"),
        (load_velocidade(), "Registros de velocidade"),
    )
    for frame, label in sources:
        if frame is None or frame.empty or "Rota" not in frame.columns:
            continue
        for raw_name in frame["Rota"].astype("string").fillna(""):
            name = re.sub(r"\s+", " ", str(raw_name or "")).strip().upper()
            if name in completed_names:
                counts[name][label] += 1

    rows: list[dict] = []
    for name, values in counts.items():
        row = {
            "Rota": name,
            "Rotas concluídas": int(values["Rotas concluídas"]),
            "Registros de peso": int(values["Registros de peso"]),
            "Registros de KM": int(values["Registros de KM"]),
            "Registros de velocidade": int(values["Registros de velocidade"]),
        }
        row["Total de ocorrências"] = sum(value for key, value in row.items() if key != "Rota")
        rows.append(row)
    return sorted(rows, key=lambda row: (-int(row["Total de ocorrências"]), str(row["Rota"])))


def _normalize_ascii(value):
    if pd.isna(value):
        return value
    return unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii").strip()


def _normalize_plate_value(value):
    if pd.isna(value):
        return pd.NA
    text = _normalize_ascii(value).upper()
    text = re.sub(r"\s+", " ", text).strip()
    if not text or text in {"NAN", "NONE", "NAT", "<NA>"}:
        return pd.NA
    if "SEM" in text and "PLACA" in text:
        return "SEM PLACA"
    compact = re.sub(r"[^A-Z0-9]", "", text)
    match = re.search(r"[A-Z]{3}[0-9][A-Z0-9][0-9]{2}|[A-Z]{3}[0-9]{4}", compact)
    if match:
        plate = match.group(0)
        return _PLATE_ALIASES.get(plate, plate)
    return _PLATE_ALIASES.get(text, text)


def _is_plate_identifier(value) -> bool:
    if pd.isna(value):
        return False
    text = str(value).strip().upper()
    if text == "SEM PLACA":
        return True
    return bool(re.fullmatch(r"[A-Z]{3}[0-9][A-Z0-9][0-9]{2}|[A-Z]{3}[0-9]{4}", text))


def _is_plate_or_asset_identifier(value) -> bool:
    if _is_plate_identifier(value):
        return True
    if pd.isna(value):
        return False
    text = _normalize_ascii(value).upper().strip()
    return bool(re.fullmatch(r"[A-Z0-9][A-Z0-9 ]{1,39}", text))


def _is_forklift_identifier(value) -> bool:
    if pd.isna(value):
        return False
    text = _normalize_ascii(value).upper().strip()
    return "EMPILHADEIRA" in text


def _is_stock_identifier(value) -> bool:
    if pd.isna(value):
        return False
    text = _normalize_ascii(value).upper().strip()
    return "ESTOQUE" in text


def _is_equipment_identifier(value) -> bool:
    if pd.isna(value):
        return False
    text = _normalize_ascii(value).upper().strip()
    return "EQUIPAMENTO" in text


def _normalize_plate_series(series: pd.Series) -> pd.Series:
    if series is None:
        return pd.Series(dtype="string")
    return series.apply(_normalize_plate_value).astype("string")


def _normalize_text_column(df: pd.DataFrame, column: str) -> None:
    if column not in df.columns:
        return
    series = df[column].astype("string").str.strip()
    series = series.mask(series.str.lower().isin(["", "nan", "none", "nat", "<na>"]), pd.NA)
    df[column] = series


def _normalize_combustivel_value(value):
    if pd.isna(value):
        return pd.NA
    text = re.sub(r"\s+", " ", str(value).strip())
    if not text or text.lower() in {"nan", "none", "nat", "<na>"}:
        return pd.NA

    key = _normalize_ascii(text).upper()
    compact = re.sub(r"[^A-Z0-9]", "", key)
    if compact in {"DIESELS10", "S10", "DIESELS010"}:
        return "Diesel S10"
    if compact in {"DIESELS50", "S50", "DIESELS050"}:
        return "Diesel S50"
    if compact == "DIESEL":
        return "Diesel"
    if "ARLA" in compact and "32" in compact:
        return "Arla 32"
    if "GASOLINAADITIVADA" in compact:
        return "Gasolina Aditivada"
    if "GASOLINACOMUM" in compact:
        return "Gasolina Comum"

    normalized = text.title()
    normalized = re.sub(r"\bS\s*(\d+)\b", lambda match: f"S{match.group(1)}", normalized, flags=re.IGNORECASE)
    normalized = re.sub(r"\bArla\b", "Arla", normalized, flags=re.IGNORECASE)
    return normalized


def _normalize_combustivel_column(df: pd.DataFrame) -> None:
    if "Combustivel" not in df.columns:
        return
    df["Combustivel"] = df["Combustivel"].apply(_normalize_combustivel_value).astype("string")


def _normalize_category_value(value, *, default: str = "Transporte") -> str:
    try:
        missing = pd.isna(value)
    except TypeError:
        missing = False
    raw = str(default if missing or value is None else value).strip()
    key = _normalize_ascii(raw).lower()
    if key == "vex":
        return "Vex"
    if key in {"freteiro", "freteiros", "frete"}:
        return "Freteiro"
    if key in {"empilhadeira", "empilhadeiras"}:
        return "Empilhadeira"
    if key in {"estoque", "estoques"}:
        return "Estoque"
    if key in {"equipamento", "equipamentos"}:
        return "Equipamento"
    return "Transporte"


def _normalize_category_column(df: pd.DataFrame, *, default: str = "Transporte") -> None:
    if "Categoria" not in df.columns:
        df["Categoria"] = default
    else:
        _normalize_text_column(df, "Categoria")
        df["Categoria"] = df["Categoria"].fillna(default)
        df["Categoria"] = df["Categoria"].apply(lambda value: _normalize_category_value(value, default=default))
    _force_equipment_category(df)


def _force_equipment_category(df: pd.DataFrame) -> None:
    if df.empty or "PLACA" not in df.columns or "Categoria" not in df.columns:
        return
    forklift_mask = df["PLACA"].apply(_is_forklift_identifier)
    if forklift_mask.any():
        df.loc[forklift_mask, "Categoria"] = "Empilhadeira"
    mask = df["PLACA"].apply(_is_equipment_identifier)
    if mask.any():
        df.loc[mask, "Categoria"] = "Equipamento"
    stock_mask = df["PLACA"].apply(_is_stock_identifier)
    if stock_mask.any():
        df.loc[stock_mask, "Categoria"] = "Estoque"


def _normalize_tipo_value(value):
    if pd.isna(value):
        return "Outros"
    text = _normalize_ascii(value).upper()
    if not text:
        return "Outros"
    if "PEDAG" in text:
        return "Pedágio"
    if "IPVA" in text:
        return "IPVA"
    if "SEGUR" in text or "APOLI" in text:
        return "Seguro"
    if "RASTREAD" in text:
        return "Rastreador"
    if "TAXI" in text:
        return "Táxi"
    if "EXTRA" in text:
        return "Extras"
    if "LICENCI" in text:
        return "Licenciamento"
    if "DPVAT" in text:
        return "DPVAT"
    return str(value).strip().title()


def _read_plate_registry() -> pd.DataFrame:
    cache = _PLATE_REGISTRY_CACHE
    with cache["lock"]:
        version = _db_version("placas")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy()

        try:
            df = _read_database_table("placas", _PLACAS_COLUMNS)
        except Exception:
            df = _empty(_PLACAS_COLUMNS)
        if not df.empty:
            df = df[_PLACAS_COLUMNS].copy()
            df["PLACA"] = _normalize_plate_series(df["PLACA"])
            _normalize_category_column(df)
            df["Diaria"] = pd.to_numeric(df["Diaria"], errors="coerce").fillna(0.0).clip(lower=0)
            df = df.dropna(subset=["PLACA"]).drop_duplicates(subset=["PLACA"], keep="last")
            df = df[df["PLACA"].apply(_is_plate_or_asset_identifier)]
        else:
            df = _empty(_PLACAS_COLUMNS)

        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy()


def _apply_plate_categories(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty or "PLACA" not in df.columns:
        return df
    registry = _read_plate_registry()
    if registry.empty:
        return df
    mapping = dict(zip(registry["PLACA"].astype("string"), registry["Categoria"].astype("string")))
    if not mapping:
        return df
    df = df.copy()
    if "Categoria" not in df.columns:
        df["Categoria"] = "Transporte"
    mapped = df["PLACA"].astype("string").map(mapping)
    mask = mapped.notna()
    df.loc[mask, "Categoria"] = mapped.loc[mask]
    return df


def _derived_plate_registry() -> pd.DataFrame:
    frames = []
    for loader in (
        load_combustivel,
        load_combustivel_km,
        load_empilhadeira_horas,
        load_manutencao,
        load_pneus,
        load_pedagio,
        load_peso,
        load_rodagem_rota,
        load_rotas,
        load_velocidade,
    ):
        try:
            df = loader()
        except Exception:
            continue
        if df.empty or "PLACA" not in df.columns:
            continue
        cols = ["PLACA", "Categoria"] if "Categoria" in df.columns else ["PLACA"]
        frame = df[cols].copy()
        if "Categoria" not in frame.columns:
            frame["Categoria"] = "Transporte"
        frames.append(frame)
    if not frames:
        return _empty(_PLACAS_COLUMNS)
    df = pd.concat(frames, ignore_index=True)
    df["PLACA"] = _normalize_plate_series(df["PLACA"])
    _normalize_category_column(df)
    df = df.dropna(subset=["PLACA"])
    df = df[df["PLACA"].apply(_is_plate_or_asset_identifier)]
    if df.empty:
        return _empty(_PLACAS_COLUMNS)
    grouped = (
        df.groupby("PLACA", as_index=False)["Categoria"]
        .agg(
            lambda values: (
                "Estoque"
                if any(_normalize_category_value(value) == "Estoque" for value in values)
                else (
                    "Empilhadeira"
                    if any(_normalize_category_value(value) == "Empilhadeira" for value in values)
                    else (
                        "Equipamento"
                        if any(_normalize_category_value(value) == "Equipamento" for value in values)
                        else (
                            "Vex"
                            if any(_normalize_category_value(value) == "Vex" for value in values)
                            else ("Freteiro" if any(_normalize_category_value(value) == "Freteiro" for value in values) else "Transporte")
                        )
                    )
                )
            )
        )
    )
    grouped["Diaria"] = 0.0
    return grouped.sort_values("PLACA").reset_index(drop=True)


def load_placas() -> pd.DataFrame:
    # Toda gravacao nova sincroniza o cadastro de placas. Assim, somente a
    # versao desse cadastro precisa invalidar a lista; usar as versoes de todas
    # as tabelas fazia qualquer lancamento reconstruir a frota inteira.
    version = _db_version("placas")
    with _PLACAS_CACHE["lock"]:
        cached = _PLACAS_CACHE.get("df")
        if cached is not None and _PLACAS_CACHE.get("mtime") == version:
            return cached.copy()

    registered = _read_plate_registry()
    # Em instalacoes atuais, dashboard_placas e a fonte oficial e todos os
    # fluxos de gravacao a mantem sincronizada. A varredura das demais tabelas
    # fica apenas como compatibilidade para uma base antiga ainda sem cadastro.
    frames = [registered] if not registered.empty else [_derived_plate_registry()]
    frames = [df for df in frames if not df.empty]
    if not frames:
        df = _empty(_PLACAS_COLUMNS)
    else:
        df = pd.concat(frames, ignore_index=True)
        df["PLACA"] = _normalize_plate_series(df["PLACA"])
        _normalize_category_column(df)
        df["Diaria"] = pd.to_numeric(df["Diaria"], errors="coerce").fillna(0.0).clip(lower=0)
        df = df.dropna(subset=["PLACA"]).drop_duplicates(subset=["PLACA"], keep="last")
        df = df[df["PLACA"].apply(_is_plate_or_asset_identifier)]
        df = df[_PLACAS_COLUMNS].sort_values("PLACA").reset_index(drop=True)

    with _PLACAS_CACHE["lock"]:
        _PLACAS_CACHE["mtime"] = version
        _PLACAS_CACHE["df"] = df.copy()
    return df.copy()


def _normalize_mes(df: pd.DataFrame) -> None:
    if "Mes" not in df.columns:
        df["Mes"] = pd.NA

    mes_raw = df["Mes"]
    mes_text = mes_raw.astype("string").str.strip()
    mes_dt = pd.to_datetime(mes_raw, errors="coerce")
    valid_mes = mes_dt.notna()
    if valid_mes.any():
        mes_text.loc[valid_mes] = mes_dt.loc[valid_mes].dt.to_period("M").astype(str)

    if "Data" in df.columns:
        data_dt = pd.to_datetime(df["Data"], errors="coerce")
        empty_mes = mes_text.isna() | mes_text.str.lower().isin(["", "nan", "none", "nat", "<na>"])
        valid_data = empty_mes & data_dt.notna()
        if valid_data.any():
            mes_text.loc[valid_data] = data_dt.loc[valid_data].dt.to_period("M").astype(str)

    mes_text = mes_text.mask(mes_text.str.lower().isin(["", "nan", "none", "nat", "<na>"]), pd.NA)
    df["Mes"] = mes_text


def _group_sum(
    df: pd.DataFrame,
    group_col: str,
    value_col: str = "Custo",
    *,
    sort_by: str = "value",
) -> dict:
    if df is None or df.empty or group_col not in df.columns or value_col not in df.columns:
        return {group_col: [], value_col: []}

    data = df.dropna(subset=[group_col]).copy()
    data[value_col] = pd.to_numeric(data[value_col], errors="coerce")
    data = data.dropna(subset=[value_col])
    if data.empty:
        return {group_col: [], value_col: []}

    grouped = data.groupby(group_col, as_index=False)[value_col].sum()
    if sort_by == "group":
        grouped = grouped.sort_values(group_col)
    else:
        grouped = grouped.sort_values(value_col, ascending=False)
    return grouped.to_dict(orient="list")


def _unique_sorted(df: pd.DataFrame, column: str) -> list:
    if df is None or column not in df.columns:
        return []
    series = df[column].dropna()
    if series.empty:
        return []
    series = series.astype("string").str.strip()
    series = series[(series != "") & (~series.str.lower().isin(["nan", "none", "nat", "<na>"]))]
    return sorted(series.unique().tolist())


def _unique_years(df: pd.DataFrame) -> list[int]:
    if df is None or "Mes" not in df.columns:
        return []
    periodos = pd.to_datetime(df["Mes"], errors="coerce")
    return sorted({int(ano) for ano in periodos.dt.year.dropna().unique()})


def _parse_int(value, *, min_value: int | None = None, max_value: int | None = None) -> int | None:
    if isinstance(value, (list, tuple)):
        value = next((item for item in value if item not in (None, "", "Todos")), None)
    if value in (None, "", "Todos"):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if min_value is not None and parsed < min_value:
        return None
    if max_value is not None and parsed > max_value:
        return None
    return parsed


def _normalize_categoria(series: pd.Series) -> pd.Series:
    if series is None:
        return pd.Series(dtype="string")
    return series.astype("string").fillna("").apply(lambda value: _normalize_ascii(value).strip().lower())


def _exclude_vex(df: pd.DataFrame) -> pd.DataFrame:
    if "Categoria" not in df.columns:
        return df
    mask = _normalize_categoria(df["Categoria"]) != "vex"
    return df.loc[mask].copy()


def _only_transporte(df: pd.DataFrame) -> pd.DataFrame:
    if "Categoria" not in df.columns:
        return df.iloc[0:0].copy()
    mask = _normalize_categoria(df["Categoria"]) == "transporte"
    return df.loc[mask].copy()


def _only_vex(df: pd.DataFrame) -> pd.DataFrame:
    if "Categoria" not in df.columns:
        return df.iloc[0:0].copy()
    mask = _normalize_categoria(df["Categoria"]) == "vex"
    return df.loc[mask].copy()


def _registered_plates_for_category(categoria: str) -> set[str]:
    try:
        registry = load_placas()
    except Exception:
        return set()
    if registry.empty or "PLACA" not in registry.columns or "Categoria" not in registry.columns:
        return set()
    target = _normalize_category_value(categoria).lower()
    mask = _normalize_categoria(registry["Categoria"]) == target
    return set(registry.loc[mask, "PLACA"].astype("string").dropna().tolist())


def _only_registered_category(df: pd.DataFrame, categoria: str) -> pd.DataFrame:
    if df.empty or "PLACA" not in df.columns:
        return df.iloc[0:0].copy()
    plates = _registered_plates_for_category(categoria)
    if not plates:
        target = _normalize_category_value(categoria)
        if target == "Vex":
            return _only_vex(df)
        if target == "Transporte":
            return _only_transporte(df)
        return df.iloc[0:0].copy()
    filtered = df[df["PLACA"].isin(plates)].copy()
    filtered["Categoria"] = _normalize_category_value(categoria)
    return filtered


def _filter_category_param(df: pd.DataFrame, categoria: str | None) -> pd.DataFrame:
    if not categoria or categoria == "Todos":
        return df.copy()
    if df.empty or "Categoria" not in df.columns:
        return df.iloc[0:0].copy()
    target = _normalize_category_value(categoria).lower()
    mask = _normalize_categoria(df["Categoria"]) == target
    return df.loc[mask].copy()


def _filter_by_period(
    df: pd.DataFrame,
    *,
    ano: int | None = None,
    mes: int | None = None,
    meses: list[int] | None = None,
) -> pd.DataFrame:
    meses = meses or []
    if df.empty or "Mes" not in df.columns or (ano is None and mes is None and not meses):
        return df
    periodos = pd.to_datetime(df["Mes"], errors="coerce")
    mask = periodos.notna()
    if ano is not None:
        mask &= periodos.dt.year == ano
    if mes is not None:
        mask &= periodos.dt.month == mes
    if meses:
        mask &= periodos.dt.month.isin(meses)
    return df.loc[mask].copy()


def _as_list(raw) -> list:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        return list(raw)
    return [raw]


def _parse_mes_list(raw) -> list[str]:
    meses: list[str] = []
    for value in _as_list(raw):
        if value in (None, "", "Todos"):
            continue
        for part in str(value).split(","):
            mes = part.strip()
            if mes and mes.lower() != "todos":
                meses.append(mes)
    return meses


def _parse_mes_int_list(raw) -> list[int]:
    meses: list[int] = []
    for value in _as_list(raw):
        if value in (None, "", "Todos"):
            continue
        for part in str(value).split(","):
            part = part.strip()
            if not part or part.lower() == "todos":
                continue
            try:
                num = int(part)
            except (TypeError, ValueError):
                parsed = pd.to_datetime(part, errors="coerce")
                if pd.isna(parsed):
                    continue
                num = int(parsed.month)
            if 1 <= num <= 12:
                meses.append(num)
    return meses


def _param(params: dict | None, key: str):
    if not params:
        return None
    value = params.get(key)
    if isinstance(value, (list, tuple)):
        return next((item for item in value if item not in (None, "")), None)
    return value


def _filter_plate_param(df: pd.DataFrame, placa: object) -> pd.DataFrame:
    if not placa or placa == "Todos" or df.empty or "PLACA" not in df.columns:
        return df
    target = _normalize_plate_value(placa)
    if pd.isna(target):
        return df.iloc[0:0].copy()
    normalized = _normalize_plate_series(df["PLACA"])
    return df.loc[normalized == str(target)].copy()


def _weekly_series(df: pd.DataFrame, date_col: str, value_col: str, label: str) -> dict:
    today = pd.Timestamp.today().normalize()
    start_default = today - pd.Timedelta(days=6)
    default_index = pd.date_range(start_default, today, freq="D")
    template = {
        "Dia": default_index.strftime("%d/%m").tolist(),
        "DiaISO": default_index.strftime("%Y-%m-%d").tolist(),
        label: [0.0] * len(default_index),
    }

    if df.empty or date_col not in df.columns or value_col not in df.columns:
        return template

    dates = pd.to_datetime(df[date_col], errors="coerce")
    values = pd.to_numeric(df[value_col], errors="coerce")
    valid = dates.notna() & values.notna()
    if not valid.any():
        return template

    data = pd.DataFrame({"data": dates.loc[valid].dt.normalize(), "valor": values.loc[valid].astype("float64")})
    data = data.dropna()
    if data.empty:
        return template

    start = start_default
    end = today
    index = default_index
    window_mask = data["data"].between(start, end)
    if not window_mask.any():
        end = data["data"].max()
        if pd.isna(end):
            return template
        start = end - pd.Timedelta(days=6)
        index = pd.date_range(start, end, freq="D")
        template = {"Dia": index.strftime("%d/%m").tolist(), "DiaISO": index.strftime("%Y-%m-%d").tolist(), label: [0.0] * len(index)}
        window_mask = data["data"].between(start, end)
        if not window_mask.any():
            return template

    grouped = data.loc[window_mask].groupby("data")["valor"].sum()
    grouped = grouped.reindex(index, fill_value=0.0).astype("float64")
    return {"Dia": index.strftime("%d/%m").tolist(), "DiaISO": index.strftime("%Y-%m-%d").tolist(), label: grouped.round(2).tolist()}


def _finalize_common(
    df: pd.DataFrame,
    *,
    date_columns: list[str] | None = None,
    numeric_columns: list[str] | None = None,
    text_columns: list[str] | None = None,
    plate_columns: list[str] | None = None,
    default_category: str = "Transporte",
) -> pd.DataFrame:
    df = df.copy()
    for column in date_columns or []:
        if column in df.columns:
            df[column] = pd.to_datetime(df[column], errors="coerce")
    for column in numeric_columns or []:
        if column in df.columns:
            df[column] = pd.to_numeric(df[column], errors="coerce")
    for column in text_columns or []:
        _normalize_text_column(df, column)
    if "Combustivel" in df.columns:
        _normalize_combustivel_column(df)
    for column in plate_columns or []:
        if column in df.columns:
            df[column] = _normalize_plate_series(df[column])
    _normalize_category_column(df, default=default_category)
    _normalize_mes(df)
    return df


def load_combustivel() -> pd.DataFrame:
    cache = _COMBUSTIVEL_CACHE
    with cache["lock"]:
        version = (_db_version("combustivel"), _db_version("combustivel_km"))
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy()

        df = _read_database_table("combustivel", _COMBUSTIVEL_COLUMNS, date_columns=["Data"])
        df = _finalize_common(
            df,
            date_columns=["Data"],
            numeric_columns=["Km Rodados", "Litros", "Custo"],
            text_columns=["Combustivel", "POSTOS"],
            plate_columns=["PLACA"],
        )
        df = _apply_plate_categories(df)

        try:
            km = _read_database_table("combustivel_km", _COMBUSTIVEL_KM_COLUMNS)
            km = _finalize_common(km, numeric_columns=["Km Rodados"], plate_columns=["PLACA"])
            km = km.dropna(subset=["Mes", "Km Rodados"])
        except Exception:
            km = _empty(_COMBUSTIVEL_KM_COLUMNS)
        cache["km_rodados_mensal"] = km[_COMBUSTIVEL_KM_COLUMNS].copy()
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy()


def load_combustivel_km() -> pd.DataFrame:
    cache = _COMBUSTIVEL_KM_CACHE
    with cache["lock"]:
        version = _db_version("combustivel_km")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy()
        try:
            km = _read_database_table("combustivel_km", _COMBUSTIVEL_KM_COLUMNS)
            km = _finalize_common(km, numeric_columns=["Km Rodados"], plate_columns=["PLACA"])
            km = km.dropna(subset=["Mes", "PLACA"])
        except Exception:
            km = _empty(_COMBUSTIVEL_KM_COLUMNS)
        km = km[_COMBUSTIVEL_KM_COLUMNS].copy()
        cache["mtime"] = version
        cache["df"] = km.copy()
        return km.copy()


def load_empilhadeira_horas() -> pd.DataFrame:
    cache = _EMPILHADEIRA_HORAS_CACHE
    with cache["lock"]:
        version = _db_version("empilhadeira_horas")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy()
        try:
            horas = _read_database_table("empilhadeira_horas", _EMPILHADEIRA_HORAS_COLUMNS)
            horas = _finalize_common(horas, numeric_columns=["Horas"], plate_columns=["PLACA"])
            horas = horas.dropna(subset=["Mes", "PLACA"])
        except Exception:
            horas = _empty(_EMPILHADEIRA_HORAS_COLUMNS)
        horas = horas[_EMPILHADEIRA_HORAS_COLUMNS].copy()
        cache["mtime"] = version
        cache["df"] = horas.copy()
        return horas.copy()


def load_salarios_transporte() -> pd.DataFrame:
    cache = _SALARIOS_TRANSPORTE_CACHE
    with cache["lock"]:
        version = _db_version("salarios_transporte")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy()
        try:
            salarios = _read_database_table(
                "salarios_transporte",
                _SALARIOS_TRANSPORTE_COLUMNS,
            )
            salarios = _finalize_common(
                salarios,
                numeric_columns=["Valor"],
            )
            salarios = salarios.dropna(subset=["Mes"])
            salarios["Valor"] = (
                pd.to_numeric(salarios["Valor"], errors="coerce")
                .fillna(0.0)
                .clip(lower=0)
            )
        except Exception:
            salarios = _empty(_SALARIOS_TRANSPORTE_COLUMNS)
        salarios = (
            salarios[_SALARIOS_TRANSPORTE_COLUMNS]
            .sort_values("Mes")
            .reset_index(drop=True)
        )
        cache["mtime"] = version
        cache["df"] = salarios.copy()
        return salarios.copy()


def load_diarias_equipe() -> pd.DataFrame:
    """Carrega os totais originais dos RDVs, sem estimar valores por dia."""
    cache = _DIARIAS_EQUIPE_CACHE
    with cache["lock"]:
        version = _db_version("diarias_equipe")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy()
        try:
            diarias = _read_database_table("diarias_equipe", _DIARIAS_EQUIPE_COLUMNS)
            diarias = _finalize_common(
                diarias,
                date_columns=["Inicio", "Fim"],
                numeric_columns=["Valor"],
                text_columns=["Colaborador", "Funcao", "Arquivo", "Hash Documento"],
            )
            diarias["Valor"] = pd.to_numeric(diarias["Valor"], errors="coerce").fillna(0.0).clip(lower=0)
            diarias = diarias.dropna(subset=["Mes"])
        except Exception:
            diarias = _empty(_DIARIAS_EQUIPE_COLUMNS)
        diarias = diarias[_DIARIAS_EQUIPE_COLUMNS].sort_values(
            ["Inicio", "Colaborador"], na_position="last"
        ).reset_index(drop=True)
        cache["mtime"] = version
        cache["df"] = diarias.copy()
        return diarias.copy()


def _load_text_registry(dataset: str, columns: list[str], column: str) -> pd.DataFrame:
    cache = _TEXT_REGISTRY_CACHES.get(dataset)
    # Novos valores de combustivel/posto sao gravados no registro dedicado.
    # O historico so e consultado ao montar o cache pela primeira vez; um novo
    # abastecimento com uma opcao existente nao precisa invalidar essa lista.
    version = _db_version(dataset)
    combustivel_version = _db_version("combustivel")
    if cache is None:
        cached = None
    else:
        with cache["lock"]:
            cached = cache.get("df")
            if cached is not None and cache.get("mtime") == version:
                return cached.copy()

    frames: list[pd.DataFrame] = []
    try:
        registered = _read_database_table(dataset, columns)
        if column in registered.columns:
            frames.append(registered[[column]].copy())
    except Exception:
        pass

    historical = None
    with _COMBUSTIVEL_CACHE["lock"]:
        combustivel_mtime = _COMBUSTIVEL_CACHE.get("mtime")
        combustivel_df = _COMBUSTIVEL_CACHE.get("df")
        if (
            combustivel_df is not None
            and isinstance(combustivel_mtime, tuple)
            and combustivel_mtime
            and combustivel_mtime[0] == combustivel_version
        ):
            historical = combustivel_df
    if historical is None:
        try:
            historical = _read_database_table("combustivel", _COMBUSTIVEL_COLUMNS)
        except Exception:
            historical = None
    if historical is not None and column in historical.columns:
        frames.append(historical[[column]].copy())

    if not frames:
        df = _empty(columns)
    else:
        df = pd.concat(frames, ignore_index=True)
        _normalize_text_column(df, column)
        if column == "Combustivel":
            _normalize_combustivel_column(df)
        df = df.dropna(subset=[column]).drop_duplicates(subset=[column], keep="last")
        if df.empty:
            df = _empty(columns)
        else:
            df = df[columns].sort_values(column).reset_index(drop=True)

    if cache is not None:
        with cache["lock"]:
            cache["mtime"] = version
            cache["df"] = df.copy()
    return df.copy()


def load_combustiveis() -> pd.DataFrame:
    return _load_text_registry("combustiveis", _COMBUSTIVEIS_COLUMNS, "Combustivel")


def load_postos() -> pd.DataFrame:
    return _load_text_registry("postos", _POSTOS_COLUMNS, "POSTOS")


def _registry_values(df: pd.DataFrame, column: str, loader) -> list:
    values = set(_unique_sorted(df, column))
    try:
        registry = loader()
    except Exception:
        registry = _empty([column])
    values.update(_unique_sorted(registry, column))
    return sorted(values)


def _pneu_legacy_mask(df: pd.DataFrame) -> pd.Series:
    if df.empty or "OFICINA" not in df.columns:
        return pd.Series(False, index=df.index)
    oficina = df["OFICINA"].astype("string").fillna("").map(_normalize_ascii).str.upper()
    return oficina.str.contains("PNEU", na=False)


def _km_by_month_plate(df: pd.DataFrame) -> dict[tuple[str, str], float]:
    if df is None or df.empty or "Mes" not in df.columns or "Km Rodados" not in df.columns:
        return {}
    columns = ["Mes", "Km Rodados"]
    if "PLACA" in df.columns:
        columns.append("PLACA")
    data = df[columns].copy()
    data["Km Rodados"] = pd.to_numeric(data["Km Rodados"], errors="coerce")
    data = data.dropna(subset=["Mes", "Km Rodados"])
    if data.empty:
        return {}
    if "PLACA" not in data.columns:
        data["PLACA"] = "__GERAL__"
    data["Mes"] = data["Mes"].astype("string").str.strip()
    data["PLACA"] = data["PLACA"].astype("string").fillna("__GERAL__").str.strip()
    grouped = data.groupby(["Mes", "PLACA"], dropna=False)["Km Rodados"].sum()
    return {(str(mes), str(placa)): float(value or 0.0) for (mes, placa), value in grouped.items()}


def _combined_km_metrics(_df: pd.DataFrame, km_override: pd.DataFrame | None = None) -> tuple[float, dict]:
    override_map = _km_by_month_plate(km_override) if km_override is not None else {}
    monthly = defaultdict(float)
    for mes, placa in sorted(override_map):
        monthly[mes] += override_map.get((mes, placa), 0.0)
    total = sum(monthly.values())
    meses = sorted(monthly)
    return total, {"Mes": meses, "Km Rodados": [round(monthly[mes], 3) for mes in meses]}


def agg_combustivel(df: pd.DataFrame, *, km_override: pd.DataFrame | None = None) -> dict:
    custo_total = float(pd.to_numeric(df.get("Custo"), errors="coerce").sum()) if "Custo" in df else 0.0
    km_total, km_mensal = _combined_km_metrics(df, km_override)
    litros_total = float(pd.to_numeric(df.get("Litros"), errors="coerce").sum()) if "Litros" in df else 0.0
    custo_por_km = (custo_total / km_total) if km_total else 0.0
    km_por_litro = (km_total / litros_total) if litros_total else 0.0
    custo_por_litro = (custo_total / litros_total) if litros_total else 0.0
    meses_distintos = df["Mes"].dropna().unique() if "Mes" in df else []
    media_mensal = float(custo_total / len(meses_distintos)) if len(meses_distintos) else 0.0

    return {
        "km_total": km_total,
        "litros_total": litros_total,
        "custo_total": custo_total,
        "media_mensal": media_mensal,
        "custo_por_km": custo_por_km,
        "km_por_litro": km_por_litro,
        "custo_por_litro": custo_por_litro,
        "custo_mensal": _group_sum(df, "Mes", sort_by="group"),
        "km_mensal": km_mensal,
        "litros_mensal": _group_sum(df, "Mes", "Litros", sort_by="group"),
        "gasto_por_posto": _group_sum(df, "POSTOS"),
        "gasto_por_combustivel": _group_sum(df, "Combustivel"),
        "gasto_por_placa": _group_sum(df, "PLACA"),
        "placas": _unique_sorted(df, "PLACA"),
        "postos": _registry_values(df, "POSTOS", load_postos),
        "combustiveis": _registry_values(df, "Combustivel", load_combustiveis),
        "meses": _unique_sorted(df, "Mes"),
        "segmentos": _unique_sorted(df, "Categoria"),
        "gasto_semana": _weekly_series(df, "Data", "Custo", "Custo"),
    }


def load_manutencao() -> pd.DataFrame:
    cache = _MANUTENCAO_CACHE
    with cache["lock"]:
        version = _db_version("manutencao")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy()

        df = _read_database_table("manutencao", _MANUTENCAO_COLUMNS, date_columns=["Data"])
        df = _finalize_common(
            df,
            date_columns=["Data"],
            numeric_columns=["Custo"],
            text_columns=["OFICINA"],
            plate_columns=["PLACA"],
        )
        df = _apply_plate_categories(df)
        df = df.loc[~_pneu_legacy_mask(df)].copy()
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy()


def agg_manutencao(df: pd.DataFrame) -> dict:
    custo_total = float(pd.to_numeric(df.get("Custo"), errors="coerce").sum()) if "Custo" in df else 0.0
    total_servicos = int(len(df))
    media_servico = float(custo_total / total_servicos) if total_servicos else 0.0
    meses_distintos = df["Mes"].dropna().unique() if "Mes" in df else []
    media_mensal = float(custo_total / len(meses_distintos)) if len(meses_distintos) else 0.0

    return {
        "custo_total": custo_total,
        "total_servicos": total_servicos,
        "media_servico": media_servico,
        "media_mensal": media_mensal,
        "custo_mensal": _group_sum(df, "Mes", sort_by="group"),
        "gasto_por_placa": _group_sum(df, "PLACA"),
        "gasto_por_oficina": _group_sum(df, "OFICINA"),
        "placas": _unique_sorted(df, "PLACA"),
        "oficinas": _unique_sorted(df, "OFICINA"),
        "meses": _unique_sorted(df, "Mes"),
        "segmentos": _unique_sorted(df, "Categoria"),
        "custo_semana": _weekly_series(df, "Data", "Custo", "Custo"),
    }


def load_pneus() -> pd.DataFrame:
    cache = _PNEUS_CACHE
    with cache["lock"]:
        version = (_db_version("pneus"), _db_version("manutencao"))
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy()

        df = _read_database_table("pneus", _PNEUS_COLUMNS, date_columns=["Data"])
        df = _finalize_common(
            df,
            date_columns=["Data"],
            numeric_columns=["Quantidade", "Custo"],
            text_columns=["Fornecedor", "Medida", "Observacao"],
            plate_columns=["PLACA"],
        )
        df = _apply_plate_categories(df)

        try:
            manutencao = _read_database_table("manutencao", _MANUTENCAO_COLUMNS, date_columns=["Data"])
            manutencao = _finalize_common(
                manutencao,
                date_columns=["Data"],
                numeric_columns=["Custo"],
                text_columns=["OFICINA"],
                plate_columns=["PLACA"],
            )
            manutencao = _apply_plate_categories(manutencao)
            legacy = manutencao.loc[_pneu_legacy_mask(manutencao)].copy()
        except Exception:
            legacy = _empty(_MANUTENCAO_COLUMNS)

        if not legacy.empty:
            legacy_pneus = pd.DataFrame(
                {
                    "Data": legacy.get("Data"),
                    "Mes": legacy.get("Mes"),
                    "PLACA": pd.NA,
                    "Categoria": "Transporte",
                    "Fornecedor": legacy.get("OFICINA"),
                    "Quantidade": pd.NA,
                    "Medida": "",
                    "Custo": legacy.get("Custo"),
                    "Observacao": "Origem: manutenção",
                }
            )
            df = pd.concat([df, legacy_pneus[_PNEUS_COLUMNS]], ignore_index=True)

        if not df.empty:
            dedupe_cols = ["Data", "Mes", "Fornecedor", "Custo"]
            df = df.drop_duplicates(subset=[column for column in dedupe_cols if column in df.columns], keep="first")
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy()


def load_hoteis() -> pd.DataFrame:
    cache = _HOTEIS_CACHE
    with cache["lock"]:
        version = _db_version("hoteis")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy()

        df = _read_database_table("hoteis", _HOTEIS_COLUMNS, date_columns=["Data"])
        df = _finalize_common(
            df,
            date_columns=["Data"],
            numeric_columns=["Valor", "Dias"],
            text_columns=["Motorista", "Ajudante", "Cidade", "Hotel", "Tipo"],
        )
        if "Categoria" not in df.columns:
            df["Categoria"] = "Transporte"
        else:
            empty_category = df["Categoria"].isna() | df["Categoria"].astype("string").str.strip().eq("")
            df.loc[empty_category, "Categoria"] = "Transporte"
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy()


def load_hoteis_manual() -> pd.DataFrame:
    """Retorna somente as linhas que podem ser editadas diretamente no dashboard."""
    df = load_hoteis()
    if "Reserva ID" not in df.columns:
        return df
    return df.loc[df["Reserva ID"].isna()].copy()


def _load_alertas_vex_seed() -> pd.DataFrame:
    if not _ALERTAS_VEX_SEED_PATH.exists():
        return _empty(_ALERTAS_VEX_COLUMNS)
    try:
        seed = pd.read_csv(_ALERTAS_VEX_SEED_PATH, sep=";", encoding="utf-8")
    except Exception:
        return _empty(_ALERTAS_VEX_COLUMNS)
    for column in _ALERTAS_VEX_COLUMNS:
        if column not in seed.columns:
            seed[column] = pd.NA
    return seed[_ALERTAS_VEX_COLUMNS].copy()


def load_alertas_vex() -> pd.DataFrame:
    cache = _ALERTAS_VEX_CACHE
    seed_version = _ALERTAS_VEX_SEED_PATH.stat().st_mtime_ns if _ALERTAS_VEX_SEED_PATH.exists() else 0
    version = (_db_version("alertas_vex"), seed_version)
    with cache["lock"]:
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy()

        try:
            database_rows = _read_database_table("alertas_vex", _ALERTAS_VEX_COLUMNS, date_columns=["Data"])
        except Exception:
            database_rows = _empty(_ALERTAS_VEX_COLUMNS)
        seed_rows = _load_alertas_vex_seed()
        frames = [frame for frame in (seed_rows, database_rows) if not frame.empty]
        df = pd.concat(frames, ignore_index=True) if frames else _empty(_ALERTAS_VEX_COLUMNS)
        df = _finalize_common(
            df,
            date_columns=["Data"],
            text_columns=["Local", "IGN"],
            plate_columns=["PLACA"],
            default_category="Vex",
        )
        df["Categoria"] = "Vex"
        ign_normalized = df["IGN"].astype("string").fillna("").map(_normalize_ascii).str.lower().str.strip()
        df["IGN"] = ign_normalized.map(
            lambda value: "Ligado" if value in {"ligado", "on", "1", "true", "sim"} else "Desligado"
        )
        df = df.dropna(subset=["Data", "PLACA"])
        # O cadastro de alertas guarda somente ocorrências reais: veículo com
        # ignição ligada aos sábados ou domingos. Registros antigos que foram
        # importados apenas para conferência também deixam de aparecer.
        df = df[df["Data"].dt.dayofweek.isin([5, 6]) & df["IGN"].eq("Ligado")].copy()
        df = df.drop_duplicates(subset=["Data", "PLACA", "Local", "IGN"], keep="last")
        df = df.sort_values("Data", ascending=False).reset_index(drop=True)
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy()


def data_alertas_vex(params: dict | None = None) -> dict:
    params = params or {}
    all_rows = load_alertas_vex()
    df = all_rows.copy()
    ano = _parse_int(_param(params, "ano"))
    meses = _parse_mes_list(params.get("mes"))
    placa = _param(params, "placa")
    if ano is not None:
        df = df[df["Data"].dt.year == ano]
    if meses:
        df = df[df["Mes"].isin(meses)]
    if placa and placa != "Todos":
        df = df[df["PLACA"] == _normalize_plate_value(placa)]

    weekend = df.copy()
    day_names = {5: "Sábado", 6: "Domingo"}
    ranking_placas: list[dict] = []
    if not weekend.empty:
        ranking = (
            weekend.assign(_Dia=weekend["Data"].dt.normalize())
            .groupby("PLACA", as_index=False)
            .agg(Alertas=("PLACA", "size"), Dias=("_Dia", "nunique"))
            .sort_values(["Dias", "Alertas", "PLACA"], ascending=[False, False, True])
            .head(10)
            .reset_index(drop=True)
        )
        ranking.insert(0, "Posição", range(1, len(ranking) + 1))
        ranking_placas = [
            {
                "Posição": int(row.Posição),
                "PLACA": str(row.PLACA),
                "Dias": int(row.Dias),
            }
            for row in ranking.itertuples(index=False)
        ]

    def public_records(source: pd.DataFrame, *, include_day: bool = False) -> list[dict]:
        records: list[dict] = []
        for row in source.itertuples(index=False):
            timestamp = pd.to_datetime(row.Data, errors="coerce")
            if pd.isna(timestamp):
                continue
            item = {
                "Data": timestamp.strftime("%d/%m/%Y %H:%M:%S"),
                "DataISO": timestamp.isoformat(),
                "Mes": timestamp.strftime("%Y-%m"),
                "PLACA": str(row.PLACA),
                "Local": "" if pd.isna(row.Local) else str(row.Local),
                "IGN": str(row.IGN),
            }
            if include_day:
                item["Dia"] = day_names.get(timestamp.dayofweek, "")
            records.append(item)
        return records

    return {
        "alertas": public_records(weekend, include_day=True),
        "registros": public_records(df),
        "alertas_total": int(weekend.shape[0]),
        "placas_alerta": int(weekend["PLACA"].nunique()) if not weekend.empty else 0,
        "dias_alerta": int(weekend["Data"].dt.normalize().nunique()) if not weekend.empty else 0,
        "registros_total": int(df.shape[0]),
        "ranking_placas": ranking_placas,
        "anos": sorted({int(value) for value in all_rows["Data"].dt.year.dropna().unique()}, reverse=True),
        "placas": _unique_sorted(all_rows, "PLACA"),
    }


def agg_hoteis(df: pd.DataFrame) -> dict:
    reservas = df[df["Data"].notna()].copy() if "Data" in df.columns else df.copy()
    if "Data" in reservas.columns:
        reservas["Data"] = pd.to_datetime(reservas["Data"], errors="coerce")
    valor_total = float(pd.to_numeric(reservas.get("Valor"), errors="coerce").fillna(0).sum()) if "Valor" in reservas else 0.0
    reservas_total = int(reservas.shape[0])
    meses_distintos = reservas["Mes"].dropna().unique() if "Mes" in reservas else []
    media_mensal = float(valor_total / len(meses_distintos)) if len(meses_distintos) else 0.0
    valor_medio_reserva = float(valor_total / reservas_total) if reservas_total else 0.0
    col_nao_planejada = next(
        (
            col
            for col in reservas.columns
            if str(col).strip().upper().replace(" ", "") in {"NAOPLANEJADA", "NAOPLANEJADAS"}
        ),
        None,
    )
    if col_nao_planejada:
        flag_series = pd.to_numeric(reservas[col_nao_planejada], errors="coerce").fillna(0)
        reservas = reservas.assign(_NaoPlanejada=flag_series.astype("int64"))
    else:
        reservas = reservas.assign(_NaoPlanejada=0)

    if "Data" in reservas.columns and "Valor" in reservas.columns:
        mask_sabado = reservas["Data"].dt.dayofweek.isin([4, 5]).fillna(False)
        mask_nao_planejada = reservas["_NaoPlanejada"] == 1
        mask_nao_planejada_total = mask_nao_planejada | mask_sabado
        valor_sabado = float(reservas.loc[mask_sabado, "Valor"].fillna(0).sum())
        valor_nao_planejado = float(reservas.loc[mask_nao_planejada_total, "Valor"].fillna(0).sum())
        reservas_nao_planejadas = int(mask_nao_planejada_total.sum())
    else:
        valor_sabado = 0.0
        valor_nao_planejado = 0.0
        reservas_nao_planejadas = 0

    semanal = _weekly_series(reservas, "Data", "Valor", "Valor")
    if "DiaISO" in semanal:
        nao_planejada_por_dia = (
            reservas.loc[reservas["_NaoPlanejada"] == 1, "Data"].dt.normalize().value_counts()
            if "Data" in reservas.columns
            else pd.Series(dtype="int64")
        )
        semanal["NaoPlanejada"] = [
            bool(nao_planejada_por_dia.get(pd.to_datetime(iso, errors="coerce").normalize(), 0))
            if pd.notna(pd.to_datetime(iso, errors="coerce"))
            else False
            for iso in semanal["DiaISO"]
        ]
    else:
        semanal["NaoPlanejada"] = []

    return {
        "valor_total": valor_total,
        "reservas_total": reservas_total,
        "media_mensal": media_mensal,
        "valor_medio_reserva": valor_medio_reserva,
        "valor_mensal": _group_sum(reservas, "Mes", "Valor", sort_by="group"),
        "valor_por_cidade": _group_sum(reservas, "Cidade", "Valor"),
        "valor_por_hotel": _group_sum(reservas, "Hotel", "Valor"),
        "meses": _unique_sorted(reservas, "Mes"),
        "cidades": _unique_sorted(reservas, "Cidade"),
        "hoteis": _unique_sorted(reservas, "Hotel"),
        "valor_semana": semanal,
        "valor_sabado": valor_sabado,
        "valor_nao_planejado": valor_nao_planejado,
        "reservas_nao_planejadas": reservas_nao_planejadas,
    }


def load_pedagio() -> pd.DataFrame:
    migrate_pedagio_insurance_totals()
    cache = _PEDAGIO_CACHE
    with cache["lock"]:
        version = _db_version("pedagio")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy(deep=False)

        df = _read_database_table("pedagio", _PEDAGIO_COLUMNS, date_columns=["Data", "Inicio", "Fim"])
        df = _finalize_common(
            df,
            date_columns=["Data", "Inicio", "Fim"],
            numeric_columns=["Custo"],
            text_columns=["Tipo"],
            plate_columns=["PLACA"],
        )
        df = _apply_plate_categories(df)
        if "Tipo" in df.columns:
            df["Tipo"] = df["Tipo"].apply(_normalize_tipo_value).astype("string")
        df["Tipo"] = df["Tipo"].fillna("Outros")
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy(deep=False)


def load_aluguel_veiculos() -> pd.DataFrame:
    cache = _ALUGUEL_VEICULOS_CACHE
    with cache["lock"]:
        version = _db_version("aluguel_veiculos")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy(deep=False)

        df = _read_database_table(
            "aluguel_veiculos",
            _ALUGUEL_VEICULOS_COLUMNS,
            date_columns=["Data", "Inicio", "Fim"],
        )
        df = _finalize_common(
            df,
            date_columns=["Data", "Inicio", "Fim"],
            numeric_columns=["Custo"],
            text_columns=["Fornecedor", "Observacao"],
            plate_columns=["PLACA"],
            default_category="Vex",
        )
        if "Data" in df.columns:
            for column in ("Inicio", "Fim"):
                df[column] = df[column].fillna(df["Data"])
        df["Categoria"] = "Vex"
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy(deep=False)


def _expand_aluguel_periods(df: pd.DataFrame) -> pd.DataFrame:
    """Completa todos os meses da locação, repetindo o valor mensal informado."""
    if df is None or df.empty:
        return df.copy() if isinstance(df, pd.DataFrame) else _empty(_ALUGUEL_VEICULOS_COLUMNS)

    source = df.copy()
    inicio_values = pd.to_datetime(source.get("Inicio"), errors="coerce")
    fim_values = pd.to_datetime(source.get("Fim"), errors="coerce")
    grouped: dict[tuple, dict] = {}
    passthrough: list[dict] = []

    def key_text(value) -> str:
        try:
            if pd.isna(value):
                return ""
        except (TypeError, ValueError):
            pass
        return str(value).strip()

    for position, (_, row) in enumerate(source.iterrows()):
        inicio = inicio_values.iloc[position]
        fim = fim_values.iloc[position]
        if pd.isna(inicio) or pd.isna(fim) or fim < inicio:
            passthrough.append(row.to_dict())
            continue
        key = (
            inicio.date(),
            fim.date(),
            key_text(row.get("PLACA")),
            key_text(row.get("Fornecedor")),
            key_text(row.get("Observacao")),
            key_text(row.get("Categoria")),
        )
        item = grouped.setdefault(key, {"row": row.to_dict(), "rows_by_month": {}})
        month = key_text(row.get("Mes"))
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            data = pd.to_datetime(row.get("Data"), errors="coerce")
            month = data.strftime("%Y-%m") if pd.notna(data) else inicio.strftime("%Y-%m")
        item["rows_by_month"].setdefault(month, row.to_dict())

    expanded = passthrough
    for (inicio, fim, *_), item in grouped.items():
        months = list(pd.period_range(start=inicio, end=fim, freq="M"))
        template = item["row"]
        monthly_value = pd.to_numeric(pd.Series([template.get("Custo")]), errors="coerce").iloc[0]
        monthly_value = float(monthly_value) if pd.notna(monthly_value) else 0.0
        for month in months:
            month_key = str(month)
            month_start = month.start_time.date()
            existing = item["rows_by_month"].get(month_key)
            output = dict(existing or template)
            output["Data"] = output.get("Data") if existing else max(inicio, month_start)
            output["Mes"] = month_key
            output["Inicio"] = inicio
            output["Fim"] = fim
            output["Custo"] = output.get("Custo") if existing else monthly_value
            output["Categoria"] = "Vex"
            expanded.append(output)

    result = pd.DataFrame(expanded)
    for column in source.columns:
        if column not in result.columns:
            result[column] = pd.NA
    result = result[source.columns]
    result.attrs = source.attrs.copy()
    return result


def agg_aluguel_veiculos(df: pd.DataFrame) -> dict:
    df = _expand_aluguel_periods(df)
    custo_total = float(pd.to_numeric(df.get("Custo"), errors="coerce").sum()) if "Custo" in df else 0.0
    meses_distintos = df["Mes"].dropna().unique() if "Mes" in df else []
    return {
        "custo_total": custo_total,
        "media_mensal": float(custo_total / len(meses_distintos)) if len(meses_distintos) else 0.0,
        "custo_mensal": _group_sum(df, "Mes", "Custo", sort_by="group"),
        "gasto_por_placa": _group_sum(df, "PLACA", "Custo"),
        "gasto_por_fornecedor": _group_sum(df, "Fornecedor", "Custo"),
        "placas": _unique_sorted(df, "PLACA"),
        "fornecedores": _unique_sorted(df, "Fornecedor"),
        "meses": _unique_sorted(df, "Mes"),
    }


def load_peso() -> pd.DataFrame:
    cache = _PESO_CACHE
    with cache["lock"]:
        version = _db_version("peso")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy(deep=False)

        df = _read_database_table("peso", _PESO_COLUMNS, date_columns=["Data"])
        df = _finalize_common(
            df,
            date_columns=["Data"],
            numeric_columns=["Peso", "Valor"],
            text_columns=["Cidade", "Rota"],
            plate_columns=["PLACA"],
        )
        df = _apply_plate_categories(df)
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy(deep=False)


def load_rodagem_rota() -> pd.DataFrame:
    cache = _RODAGEM_ROTA_CACHE
    with cache["lock"]:
        version = _db_version("rodagem_rota")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy(deep=False)

        df = _read_database_table("rodagem_rota", _RODAGEM_ROTA_COLUMNS)
        df = _finalize_common(
            df,
            numeric_columns=["Km Rodados"],
            text_columns=["Rota"],
            plate_columns=["PLACA"],
        )
        df = _apply_plate_categories(df)
        if "Categoria" not in df.columns:
            df["Categoria"] = "Transporte"
        if "Rota" in df.columns:
            df["Rota"] = df["Rota"].astype("string").fillna("").str.strip().str.upper()
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy(deep=False)


def load_rotas() -> pd.DataFrame:
    cache = _ROTAS_CACHE
    with cache["lock"]:
        version = (_db_version("rotas"), _db_version("rota_entregas"))
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy(deep=False)

        df = _read_database_table(
            "rotas",
            _ROTAS_COLUMNS,
            date_columns=["Data", "Emissao", "Previsao", "Saida", "Retorno", "Importado Em", "Atualizado Em"],
        )
        df = _finalize_common(
            df,
            date_columns=["Data", "Emissao", "Previsao", "Saida", "Retorno", "Importado Em", "Atualizado Em"],
            numeric_columns=[
                "Peso Carga", "Peso Manifesto", "KM Rodados", "Horas Operacao", "Paginas", "Entregas",
            ],
            text_columns=[
                "Rota ID",
                "Hash PDF",
                "Arquivo",
                "Codigo Rota",
                "Rota",
                "Carga",
                "Veiculo",
                "Motorista",
                "Ajudante",
                "Telefone",
                "Empresa",
                "Status",
                "Observacao",
                "Texto Extraido",
            ],
            plate_columns=["PLACA"],
        )
        df = _apply_plate_categories(df)
        try:
            deliveries = load_rota_entregas()
        except Exception:
            deliveries = _empty(_ROTA_ENTREGAS_COLUMNS)
        if not deliveries.empty:
            delivery_stats = deliveries.assign(
                **{"Peso Pedido": pd.to_numeric(deliveries["Peso Pedido"], errors="coerce").fillna(0.0)}
            ).groupby("Rota ID").agg(
                **{
                    "Peso dos pedidos": ("Peso Pedido", "sum"),
                    "Quantidade de entregas": ("Entrega ID", "nunique"),
                }
            )
            order_weight = delivery_stats["Peso dos pedidos"]
            order_count = delivery_stats["Quantidade de entregas"]
        else:
            order_weight = pd.Series(dtype="float64")
            order_count = pd.Series(dtype="float64")
        original_weight = pd.to_numeric(df["Peso Carga"], errors="coerce")
        manifest_weight = pd.to_numeric(df["Peso Manifesto"], errors="coerce")
        df["Peso Manifesto"] = manifest_weight.where(manifest_weight.notna(), original_weight)
        df["Peso Carga"] = df["Rota ID"].astype("string").map(order_weight).fillna(0.0)
        df["Entregas"] = df["Rota ID"].astype("string").map(order_count).fillna(0).astype("Int64")
        elapsed_hours = (df["Retorno"] - df["Saida"]).dt.total_seconds() / 3600
        operation_hours = pd.to_numeric(df["Horas Operacao"], errors="coerce")
        df["Tempo Viagem Horas"] = elapsed_hours.where(elapsed_hours >= 0)
        df["Horas Trabalhadas"] = operation_hours.where(
            operation_hours.ge(0),
            elapsed_hours.where(elapsed_hours >= 0),
        )
        # Mantido para compatibilidade: duração representa o tempo corrido da viagem.
        df["Duracao Horas"] = df["Tempo Viagem Horas"]
        calendar_days = (df["Retorno"].dt.normalize() - df["Saida"].dt.normalize()).dt.days + 1
        df["Dias Rota"] = calendar_days.where(calendar_days > 0).astype("Int64")
        is_freighter = _normalize_categoria(df["Categoria"]).eq("freteiro")
        completed = (
            df["Saida"].notna()
            & df["Retorno"].notna()
            & (is_freighter | df["KM Rodados"].fillna(0).gt(0))
        )
        df.loc[completed, "Status"] = "Concluída"
        df.loc[~completed, "Status"] = "Pendente"
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy(deep=False)


def load_rota_entregas() -> pd.DataFrame:
    cache = _ROTA_ENTREGAS_CACHE
    with cache["lock"]:
        version = _db_version("rota_entregas")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy(deep=False)

        df = _read_database_table("rota_entregas", _ROTA_ENTREGAS_COLUMNS)
        df = _finalize_common(
            df,
            numeric_columns=["Ordem", "Peso Pedido", "Valor Nota", "Valor Recebimento", "Pagina"],
            text_columns=[
                "Entrega ID",
                "Rota ID",
                "Carga",
                "Documento",
                "Cliente Codigo",
                "Cliente",
                "Pedido Filial",
                "Pedido",
                "Vendedor",
                "Carrinho",
                "Cidade",
                "Endereco",
                "Telefone",
                "Observacao",
                "Forma Recebimento",
                "Texto Extraido",
            ],
        )
        if "Corte" in df.columns:
            df["Corte"] = df["Corte"].fillna(False).astype(bool)
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy(deep=False)


def load_velocidade() -> pd.DataFrame:
    cache = _VELOCIDADE_CACHE
    with cache["lock"]:
        version = _db_version("velocidade")
        cached = cache.get("df")
        if cached is not None and cache.get("mtime") == version:
            return cached.copy(deep=False)

        df = _read_database_table(
            "velocidade",
            _VELOCIDADE_COLUMNS,
            date_columns=["Data", "Saida", "Chegada"],
        )
        numeric_columns = [
            "Distancia Km",
            "Velocidade Maxima",
            "Limite KmH",
            "Eventos Excesso",
            "Tempo Parado Min",
            "Meta Minutos",
        ]
        df = _finalize_common(
            df,
            date_columns=["Data", "Saida", "Chegada"],
            numeric_columns=numeric_columns,
            text_columns=["Identificador", "Motorista", "Rota", "Origem", "Destino", "Observacao"],
            plate_columns=["PLACA"],
        )
        for column in numeric_columns:
            df[column] = pd.to_numeric(df[column], errors="coerce").clip(lower=0)
        df = _apply_plate_categories(df)
        for column in _VELOCIDADE_COLUMNS:
            if column not in df.columns:
                df[column] = pd.NA
        df = df[_VELOCIDADE_COLUMNS].copy()
        cache["mtime"] = version
        cache["df"] = df.copy()
        return df.copy(deep=False)


_VELOCIDADE_CALCULATED_COLUMNS = [
    "Duracao Total Min",
    "Movimento Min",
    "Velocidade Km/h",
    "Dentro da Meta",
    "Atraso Min",
]


def _velocidade_with_metrics(df: pd.DataFrame) -> pd.DataFrame:
    details = df.copy() if df is not None else _empty(_VELOCIDADE_COLUMNS)
    for column in _VELOCIDADE_COLUMNS:
        if column not in details.columns:
            details[column] = pd.NA

    for column in ("Data", "Saida", "Chegada"):
        details[column] = pd.to_datetime(details[column], errors="coerce")

    numeric_columns = [
        "Distancia Km",
        "Velocidade Maxima",
        "Limite KmH",
        "Eventos Excesso",
        "Tempo Parado Min",
        "Meta Minutos",
    ]
    for column in numeric_columns:
        details[column] = pd.to_numeric(details[column], errors="coerce").clip(lower=0)

    duration = (details["Chegada"] - details["Saida"]).dt.total_seconds().div(60.0)
    valid_duration = duration.gt(0) & duration.notna()
    duration = duration.where(valid_duration)
    stopped_for_calculation = details["Tempo Parado Min"].fillna(0.0)
    movement = (duration - stopped_for_calculation).clip(lower=0).where(valid_duration)

    valid_speed = valid_duration & movement.gt(0) & details["Distancia Km"].gt(0)
    speed = pd.Series(float("nan"), index=details.index, dtype="float64")
    speed.loc[valid_speed] = (
        details.loc[valid_speed, "Distancia Km"]
        .div(movement.loc[valid_speed].div(60.0))
        .astype("float64")
    )

    target = details["Meta Minutos"]
    target_eligible = valid_speed & target.gt(0) & target.notna()
    within_target = pd.Series(pd.NA, index=details.index, dtype="boolean")
    within_target.loc[target_eligible] = duration.loc[target_eligible].le(target.loc[target_eligible])
    delay = (duration - target).clip(lower=0).where(target_eligible)

    details["Duracao Total Min"] = duration
    details["Movimento Min"] = movement
    details["Velocidade Km/h"] = speed
    details["Dentro da Meta"] = within_target
    details["Atraso Min"] = delay
    return details[_VELOCIDADE_COLUMNS + _VELOCIDADE_CALCULATED_COLUMNS].copy()


def _velocidade_weighted_series(
    details: pd.DataFrame,
    group_column: str,
    *,
    sort_by_group: bool,
) -> dict:
    value_column = "Velocidade Km/h"
    if details.empty or group_column not in details.columns:
        return {group_column: [], value_column: []}

    valid = details[group_column].notna() & details["Velocidade Km/h"].notna()
    data = details.loc[valid, [group_column, "Distancia Km", "Movimento Min"]].copy()
    if data.empty:
        return {group_column: [], value_column: []}

    grouped = data.groupby(group_column, as_index=False).agg(
        _distancia=("Distancia Km", "sum"),
        _movimento=("Movimento Min", "sum"),
    )
    grouped[value_column] = grouped["_distancia"].div(grouped["_movimento"].div(60.0))
    if sort_by_group:
        grouped = grouped.sort_values(group_column)
    else:
        grouped = grouped.sort_values(value_column, ascending=False)
    return grouped[[group_column, value_column]].to_dict(orient="list")


def _velocidade_group_mean(
    details: pd.DataFrame,
    group_column: str,
    source_column: str,
    value_column: str,
    *,
    sort_by_group: bool,
) -> dict:
    if details.empty or group_column not in details.columns or source_column not in details.columns:
        return {group_column: [], value_column: []}
    data = details.dropna(subset=[group_column, source_column])[[group_column, source_column]].copy()
    if data.empty:
        return {group_column: [], value_column: []}
    grouped = data.groupby(group_column, as_index=False)[source_column].mean().rename(columns={source_column: value_column})
    if sort_by_group:
        grouped = grouped.sort_values(group_column)
    else:
        grouped = grouped.sort_values(value_column, ascending=False)
    return grouped.to_dict(orient="list")


def agg_velocidade(df: pd.DataFrame) -> dict:
    details = _velocidade_with_metrics(df)
    total_registros = int(len(details))
    valid_trips = details["Velocidade Km/h"].notna()
    viagens_validas = int(valid_trips.sum())

    distance = details.loc[valid_trips, "Distancia Km"]
    distancia_total = float(distance.sum()) if not distance.empty else 0.0
    weighted_rows = valid_trips
    movement_weight = float(details.loc[weighted_rows, "Movimento Min"].sum())
    velocidade_media = (
        float(details.loc[weighted_rows, "Distancia Km"].sum()) / (movement_weight / 60.0)
        if movement_weight > 0
        else 0.0
    )

    tempo_medio_min = float(details.loc[valid_trips, "Duracao Total Min"].mean()) if viagens_validas else 0.0
    movimento_medio_min = float(details.loc[valid_trips, "Movimento Min"].mean()) if viagens_validas else 0.0
    parado_values = details.loc[valid_trips, "Tempo Parado Min"].fillna(0.0)
    parado_medio_min = float(parado_values.mean()) if viagens_validas else 0.0

    target_eligible = valid_trips & details["Dentro da Meta"].notna()
    sla_percentual = (
        float(details.loc[target_eligible, "Dentro da Meta"].astype("float64").mean() * 100.0)
        if target_eligible.any()
        else None
    )
    delayed = target_eligible & details["Atraso Min"].gt(0)
    if not target_eligible.any():
        atraso_medio_min = None
    elif delayed.any():
        atraso_medio_min = float(details.loc[delayed, "Atraso Min"].mean())
    else:
        atraso_medio_min = 0.0

    maximum_speed = details.loc[valid_trips, "Velocidade Maxima"].dropna()
    velocidade_maxima = float(maximum_speed.max()) if not maximum_speed.empty else None
    informed_excess = valid_trips & details["Eventos Excesso"].notna()
    viagens_sem_excesso_percentual = (
        float(details.loc[informed_excess, "Eventos Excesso"].eq(0).mean() * 100.0)
        if informed_excess.any()
        else None
    )
    if informed_excess.any():
        total_excess_events = float(details.loc[informed_excess, "Eventos Excesso"].sum())
        informed_distance = float(details.loc[informed_excess, "Distancia Km"].sum())
        eventos_excesso_por_100_km = (
            total_excess_events / informed_distance * 100.0
            if informed_distance > 0
            else None
        )
    else:
        eventos_excesso_por_100_km = None

    sla_data = details.loc[target_eligible & details["Mes"].notna(), ["Mes", "Dentro da Meta"]].copy()
    if sla_data.empty:
        sla_mensal = {"Mes": [], "SLA %": []}
    else:
        sla_data["Dentro da Meta"] = sla_data["Dentro da Meta"].astype("float64")
        sla_grouped = (
            sla_data.groupby("Mes", as_index=False)["Dentro da Meta"]
            .mean()
            .sort_values("Mes")
        )
        sla_grouped["SLA %"] = sla_grouped["Dentro da Meta"] * 100.0
        sla_mensal = sla_grouped[["Mes", "SLA %"]].to_dict(orient="list")

    trips_data = details.loc[valid_trips & details["Mes"].notna(), ["Mes"]].copy()
    if trips_data.empty:
        viagens_mensal = {"Mes": [], "Viagens": []}
    else:
        trips_grouped = trips_data.groupby("Mes", as_index=False).size().rename(columns={"size": "Viagens"}).sort_values("Mes")
        viagens_mensal = trips_grouped.to_dict(orient="list")

    return {
        "total_registros": total_registros,
        "viagens_validas": viagens_validas,
        "distancia_total": distancia_total,
        "velocidade_media": velocidade_media,
        "velocidade_maxima": velocidade_maxima,
        "tempo_medio_min": tempo_medio_min,
        "movimento_medio_min": movimento_medio_min,
        "parado_medio_min": parado_medio_min,
        "sla_percentual": sla_percentual,
        "atraso_medio_min": atraso_medio_min,
        "viagens_sem_excesso_percentual": viagens_sem_excesso_percentual,
        "eventos_excesso_por_100_km": eventos_excesso_por_100_km,
        "velocidade_mensal": _velocidade_weighted_series(details, "Mes", sort_by_group=True),
        "velocidade_por_placa": _velocidade_weighted_series(details, "PLACA", sort_by_group=False),
        "tempo_por_rota": _velocidade_group_mean(
            details.loc[valid_trips],
            "Rota",
            "Duracao Total Min",
            "Tempo Medio Min",
            sort_by_group=False,
        ),
        "sla_mensal": sla_mensal,
        "viagens_mensal": viagens_mensal,
        "distancia_por_rota": _group_sum(details.loc[valid_trips], "Rota", "Distancia Km"),
        "anos": _unique_years(details),
        "meses": _unique_sorted(details, "Mes"),
        "placas": _unique_sorted(details, "PLACA"),
        "motoristas": _unique_sorted(details, "Motorista"),
        "rotas": _unique_sorted(details, "Rota"),
        "categorias": _unique_sorted(details, "Categoria"),
    }


def agg_peso(df: pd.DataFrame) -> dict:
    peso_total = float(pd.to_numeric(df.get("Peso"), errors="coerce").sum()) if "Peso" in df else 0.0
    valor_total = float(pd.to_numeric(df.get("Valor"), errors="coerce").sum()) if "Valor" in df else 0.0
    return {"peso_total": round(peso_total, 3), "valor_total": round(valor_total, 2)}


def agg_pedagio(df: pd.DataFrame) -> dict:
    registros = df.shape[0]
    if df.empty or "Custo" not in df:
        seguro_df = pd.DataFrame()
        other_df = df
        seguro_total = 0.0
        seguro_por_placa: dict[str, float] = {}
        seguro_por_categoria: dict[str, float] = {}
    else:
        tipo_series = df["Tipo"].astype("string").fillna("") if "Tipo" in df.columns else pd.Series("", index=df.index)
        seguro_mask = tipo_series == "Seguro"
        seguro_df = df[seguro_mask].copy()
        other_df = df[~seguro_mask].copy()
        seguro_total = 0.0
        seguro_por_placa = {}
        seguro_por_categoria = {}
        if not seguro_df.empty:
            group_columns = [column for column in ["PLACA", "Categoria"] if column in seguro_df.columns]
            if not group_columns:
                group_columns = ["Tipo"]
            for keys, group in seguro_df.groupby(group_columns, dropna=False):
                if not isinstance(keys, tuple):
                    keys = (keys,)
                monthly_totals = (
                    pd.to_numeric(group.get("Custo"), errors="coerce")
                    .groupby(group["Mes"].astype("string").fillna("") if "Mes" in group.columns else pd.Series("", index=group.index))
                    .sum()
                )
                value = float(monthly_totals.sum())
                seguro_total += value
                key_map = dict(zip(group_columns, keys))
                placa = str(key_map.get("PLACA") or "").strip()
                categoria = str(key_map.get("Categoria") or "").strip()
                if placa:
                    seguro_por_placa[placa] = seguro_por_placa.get(placa, 0.0) + value
                if categoria:
                    seguro_por_categoria[categoria] = seguro_por_categoria.get(categoria, 0.0) + value

    other_total = float(pd.to_numeric(other_df.get("Custo"), errors="coerce").sum()) if "Custo" in other_df else 0.0
    custo_total = other_total + seguro_total
    meses_distintos = df["Mes"].dropna().unique() if "Mes" in df else []
    media_mensal = float(custo_total / len(meses_distintos)) if len(meses_distintos) else 0.0
    media_valores = float(custo_total / registros) if registros else 0.0

    tipo_totais = other_df.groupby("Tipo", dropna=False)["Custo"].sum() if "Tipo" in other_df.columns and not other_df.empty else pd.Series(dtype="float64")
    if not seguro_df.empty:
        tipo_totais.loc["Seguro"] = seguro_total
    tipo_contagens = df.groupby("Tipo", dropna=False).size() if "Tipo" in df.columns and not df.empty else pd.Series(dtype="int64")
    gasto_por_placa = _group_sum(other_df, "PLACA", "Custo") if not other_df.empty else {"PLACA": [], "Custo": []}
    if seguro_por_placa:
        placa_totals = dict(zip(gasto_por_placa.get("PLACA", []), gasto_por_placa.get("Custo", [])))
        for placa, value in seguro_por_placa.items():
            placa_totals[placa] = placa_totals.get(placa, 0.0) + value
        placa_items = sorted(placa_totals.items(), key=lambda item: item[1], reverse=True)
        gasto_por_placa = {"PLACA": [item[0] for item in placa_items], "Custo": [item[1] for item in placa_items]}
    seguro_placa_items = sorted(seguro_por_placa.items(), key=lambda item: item[1], reverse=True)

    tipo_items = sorted(tipo_totais.to_dict().items(), key=lambda item: item[1], reverse=True)
    resultado = {
        "custo_total": custo_total,
        "total_lancamentos": registros,
        "media_mensal": media_mensal,
        "ticket_medio": media_valores,
        "media_valores": media_valores,
        "gasto_pedagio": float(tipo_totais.get("Pedágio", 0.0)),
        "gasto_ipva": float(tipo_totais.get("IPVA", 0.0)),
        "gasto_seguro": float(tipo_totais.get("Seguro", 0.0)),
        "gasto_rastreador": float(tipo_totais.get("Rastreador", 0.0)),
        "qtd_pedagio": int(tipo_contagens.get("Pedágio", 0)),
        "qtd_ipva": int(tipo_contagens.get("IPVA", 0)),
        "qtd_seguro": int(tipo_contagens.get("Seguro", 0)),
        "qtd_rastreador": int(tipo_contagens.get("Rastreador", 0)),
        "custo_mensal": _group_sum(df, "Mes", "Custo", sort_by="group"),
        "gasto_por_tipo": {"Tipo": [item[0] for item in tipo_items], "Custo": [item[1] for item in tipo_items]},
        "gasto_por_placa": gasto_por_placa,
        "seguro_por_placa": {"PLACA": [item[0] for item in seguro_placa_items], "Custo": [item[1] for item in seguro_placa_items]},
        "meses": _unique_sorted(df, "Mes"),
        "tipos": _unique_sorted(df, "Tipo"),
        "placas": _unique_sorted(df, "PLACA"),
        "custo_semana": _weekly_series(df, "Data", "Custo", "Custo"),
    }
    if "Categoria" in df.columns:
        gasto_por_categoria = _group_sum(other_df, "Categoria", "Custo") if not other_df.empty else {"Categoria": [], "Custo": []}
        if seguro_por_categoria:
            category_totals = dict(zip(gasto_por_categoria.get("Categoria", []), gasto_por_categoria.get("Custo", [])))
            for categoria, value in seguro_por_categoria.items():
                category_totals[categoria] = category_totals.get(categoria, 0.0) + value
            category_items = sorted(category_totals.items(), key=lambda item: item[1], reverse=True)
            gasto_por_categoria = {"Categoria": [item[0] for item in category_items], "Custo": [item[1] for item in category_items]}
        resultado["segmentos"] = _unique_sorted(df, "Categoria")
        resultado["gasto_por_categoria"] = gasto_por_categoria
    else:
        resultado["segmentos"] = []
        resultado["gasto_por_categoria"] = {"Categoria": [], "Custo": []}
    return resultado


def data_comb(params: dict | None = None) -> dict:
    params = params or {}
    df = _apply_plate_categories(load_combustivel())
    km_rodados = _apply_plate_categories(load_combustivel_km())

    ano = _parse_int(_param(params, "ano"))
    meses = _parse_mes_list(params.get("mes"))
    categoria = _param(params, "categoria") or _param(params, "segmento") or "Transporte"
    placa = _param(params, "placa")
    posto = _param(params, "posto")
    combustivel = _param(params, "combustivel")

    segmentos_disponiveis = _unique_sorted(df, "Categoria")
    df = _filter_category_param(df, categoria)
    km_rodados = _filter_category_param(km_rodados, categoria)

    df = _filter_plate_param(df, placa)
    if posto and posto != "Todos":
        df = df[df["POSTOS"] == posto]
    if combustivel and combustivel != "Todos":
        df = df[df["Combustivel"] == combustivel]

    anos_disponiveis = sorted({*_unique_years(df), *df.attrs.get("anos_sheets", [])})
    df_meses = _filter_by_period(df, ano=ano) if ano is not None else df
    meses_disponiveis = _unique_sorted(df_meses, "Mes")

    if ano is not None:
        df = _filter_by_period(df, ano=ano)
    if meses:
        df = df[df["Mes"].isin(meses)]

    km_override = None
    if isinstance(km_rodados, pd.DataFrame) and not km_rodados.empty:
        km_override = km_rodados.copy()
        if placa and placa != "Todos":
            km_override = km_override[km_override["PLACA"] == _normalize_plate_value(placa)]
        if ano is not None:
            km_override = km_override[pd.to_datetime(km_override["Mes"], errors="coerce").dt.year == ano]
        if meses:
            km_override = km_override[km_override["Mes"].isin(meses)]
        if km_override.empty:
            km_override = None

    resultado = agg_combustivel(df, km_override=km_override)
    resultado["anos"] = anos_disponiveis
    resultado["meses"] = meses_disponiveis
    resultado["segmentos"] = segmentos_disponiveis
    return resultado


def data_manu(params: dict | None = None) -> dict:
    params = params or {}
    df = _exclude_vex(load_manutencao())
    segmentos_disponiveis = _unique_sorted(df, "Categoria")

    ano = _parse_int(_param(params, "ano"))
    meses = _parse_mes_list(params.get("mes"))
    placa = _param(params, "placa")
    oficina = _param(params, "oficina")
    segmento = _param(params, "segmento") or _param(params, "categoria")

    df = _filter_plate_param(df, placa)
    if oficina and oficina != "Todos":
        df = df[df["OFICINA"] == oficina]
    df = _filter_category_param(df, segmento)

    anos_disponiveis = sorted({*_unique_years(df), *df.attrs.get("anos_sheets", [])})
    df_meses = _filter_by_period(df, ano=ano) if ano is not None else df
    meses_disponiveis = _unique_sorted(df_meses, "Mes")

    if ano is not None:
        df = _filter_by_period(df, ano=ano)
    if meses:
        df = df[df["Mes"].isin(meses)]

    resultado = agg_manutencao(df)
    resultado["anos"] = anos_disponiveis
    resultado["meses"] = meses_disponiveis
    resultado["segmentos"] = segmentos_disponiveis
    return resultado


def data_hoteis(params: dict | None = None) -> dict:
    params = params or {}
    df_total = _exclude_vex(load_hoteis())
    totais_gerais = agg_hoteis(df_total)
    df = df_total.copy()
    segmentos_disponiveis = _unique_sorted(df, "Categoria")

    ano = _parse_int(_param(params, "ano"))
    meses = _parse_mes_list(params.get("mes"))
    segmento = _param(params, "segmento") or _param(params, "categoria")
    cidade = _param(params, "cidade")
    hotel = _param(params, "hotel")

    df = _filter_category_param(df, segmento)
    if cidade and cidade != "Todos":
        df = df[df["Cidade"] == cidade]
    if hotel and hotel != "Todos":
        df = df[df["Hotel"] == hotel]

    anos_disponiveis = sorted({*_unique_years(df), *df.attrs.get("anos_sheets", [])})
    df_meses = _filter_by_period(df, ano=ano) if ano is not None else df
    meses_disponiveis = _unique_sorted(df_meses, "Mes")

    if ano is not None:
        df = _filter_by_period(df, ano=ano)
    if meses:
        df = df[df["Mes"].isin(meses)]

    resultado = agg_hoteis(df)
    resultado["valor_sabado_total"] = totais_gerais.get("valor_sabado", 0.0)
    resultado["valor_nao_planejado_total"] = totais_gerais.get("valor_nao_planejado", 0.0)
    resultado["anos"] = anos_disponiveis
    resultado["meses"] = meses_disponiveis
    resultado["segmentos"] = segmentos_disponiveis
    return resultado


def data_pedagio(params: dict | None = None) -> dict:
    params = params or {}
    all_rows = load_pedagio()
    if "Categoria" in all_rows.columns and "Tipo" in all_rows.columns:
        vex_mask = _normalize_categoria(all_rows["Categoria"]).eq("vex")
        tracker_mask = all_rows["Tipo"].astype("string").fillna("").eq("Rastreador")
        df = all_rows.loc[~vex_mask | tracker_mask].copy()
    else:
        df = _exclude_vex(all_rows)
    segmentos_disponiveis = _unique_sorted(df, "Categoria")

    ano = _parse_int(_param(params, "ano"))
    meses = _parse_mes_list(params.get("mes"))
    placa = _param(params, "placa")
    tipo = _param(params, "tipo")
    segmento = _param(params, "segmento") or _param(params, "categoria")

    df = _filter_plate_param(df, placa)
    if tipo and tipo != "Todos":
        df = df[df["Tipo"] == _normalize_tipo_value(tipo)]
    df = _filter_category_param(df, segmento)

    anos_disponiveis = sorted({*_unique_years(df), *df.attrs.get("anos_sheets", [])})
    df_meses = _filter_by_period(df, ano=ano) if ano is not None else df
    meses_disponiveis = _unique_sorted(df_meses, "Mes")

    if ano is not None:
        df = _filter_by_period(df, ano=ano)
    if meses:
        df = df[df["Mes"].isin(meses)]

    resultado = agg_pedagio(df)
    resultado["anos"] = anos_disponiveis
    resultado["meses"] = meses_disponiveis
    resultado["segmentos"] = segmentos_disponiveis
    return resultado


def _filter_velocidade_text(df: pd.DataFrame, column: str, value: object) -> pd.DataFrame:
    if not value or value == "Todos":
        return df
    if df.empty or column not in df.columns:
        return df.iloc[0:0].copy()
    target = _normalize_ascii(value).strip().casefold()
    normalized = df[column].astype("string").fillna("").apply(lambda item: _normalize_ascii(item).strip().casefold())
    return df.loc[normalized.eq(target)].copy()


def _velocidade_filtered_scope(params: dict | None = None) -> tuple[pd.DataFrame, dict[str, list]]:
    params = params or {}
    df = load_velocidade()
    anos_sheets = list(df.attrs.get("anos_sheets", []))

    ano = _parse_int(_param(params, "ano"))
    meses = _parse_mes_list(params.get("mes"))
    placa = _param(params, "placa")
    motorista = _param(params, "motorista")
    rota = _param(params, "rota")
    categoria = _param(params, "categoria") or _param(params, "segmento")

    df = _filter_plate_param(df, placa)
    df = _filter_velocidade_text(df, "Motorista", motorista)
    df = _filter_velocidade_text(df, "Rota", rota)
    df = _filter_category_param(df, categoria)

    pre_period = df.copy()
    anos_disponiveis = sorted({*_unique_years(pre_period), *anos_sheets})
    month_scope = _filter_by_period(pre_period, ano=ano) if ano is not None else pre_period
    meses_disponiveis = _unique_sorted(month_scope, "Mes")
    options = {
        "anos": anos_disponiveis,
        "meses": meses_disponiveis,
        "placas": _unique_sorted(pre_period, "PLACA"),
        "motoristas": _unique_sorted(pre_period, "Motorista"),
        "rotas": _unique_sorted(pre_period, "Rota"),
        "categorias": _unique_sorted(pre_period, "Categoria"),
    }

    if ano is not None:
        df = _filter_by_period(df, ano=ano)
    if meses:
        df = df[df["Mes"].isin(meses)].copy()
    return df, options


def velocidade_detalhes(params: dict | None = None) -> pd.DataFrame:
    df, _options = _velocidade_filtered_scope(params)
    return _velocidade_with_metrics(df).reset_index(drop=True)


def data_velocidade(params: dict | None = None) -> dict:
    df, options = _velocidade_filtered_scope(params)
    resultado = agg_velocidade(df)
    resultado.update(options)
    return resultado


def _route_record_value(value):
    if value is None or value is pd.NA:
        return None
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        try:
            return value.item()
        except (ValueError, AttributeError):
            pass
    return value


def _route_records(df: pd.DataFrame) -> list[dict]:
    if df is None or df.empty:
        return []
    return [
        {column: _route_record_value(value) for column, value in row.items()}
        for row in df.to_dict(orient="records")
    ]


def _route_filter_values(df: pd.DataFrame, column: str, raw) -> pd.DataFrame:
    values = [str(value).strip() for value in _as_list(raw) if str(value or "").strip() not in {"", "Todos"}]
    if not values or df.empty or column not in df.columns:
        return df
    normalized_targets = {_normalize_ascii(value).casefold() for value in values}
    normalized = df[column].astype("string").fillna("").apply(lambda value: _normalize_ascii(value).casefold())
    return df.loc[normalized.isin(normalized_targets)].copy()


def _completed_route_rows(routes: pd.DataFrame) -> pd.DataFrame:
    if routes.empty or "Status" not in routes.columns:
        return routes.iloc[0:0].copy()
    status = routes["Status"].astype("string").fillna("").map(_normalize_ascii).str.casefold()

    def text_present(column: str) -> pd.Series:
        if column not in routes.columns:
            return pd.Series(False, index=routes.index)
        return routes[column].astype("string").fillna("").str.strip().ne("")

    def positive_number(column: str) -> pd.Series:
        if column not in routes.columns:
            return pd.Series(False, index=routes.index)
        return pd.to_numeric(routes[column], errors="coerce").fillna(0.0).gt(0)

    saida = pd.to_datetime(routes.get("Saida", pd.Series(pd.NaT, index=routes.index)), errors="coerce")
    retorno = pd.to_datetime(routes.get("Retorno", pd.Series(pd.NaT, index=routes.index)), errors="coerce")
    route_date = pd.to_datetime(routes.get("Data", pd.Series(pd.NaT, index=routes.index)), errors="coerce")
    valid_period = saida.notna() & retorno.notna() & retorno.ge(saida)
    category = (
        routes.get("Categoria", pd.Series("", index=routes.index))
        .astype("string")
        .fillna("")
        .map(_normalize_category_value)
    )
    is_freighter = category.eq("Freteiro")
    complete = (
        status.eq("concluida")
        & text_present("Rota ID")
        & text_present("Rota")
        & text_present("PLACA")
        & text_present("Motorista")
        & route_date.notna()
        & valid_period
        & positive_number("Tempo Viagem Horas")
        & positive_number("Horas Trabalhadas")
        & positive_number("Dias Rota")
        & positive_number("Entregas")
        & positive_number("Peso Carga")
        & (is_freighter | positive_number("KM Rodados"))
    )
    return routes.loc[complete].copy()


def _allocate_shared_route_time(routes: pd.DataFrame) -> pd.DataFrame:
    """Conta uma única jornada quando várias rotas usam a mesma operação da placa."""
    source = routes.copy()
    if source.empty:
        return source
    for column in ("Horas Trabalhadas", "Tempo Viagem Horas", "Dias Rota"):
        raw_values = source[column] if column in source.columns else pd.Series(0.0, index=source.index)
        values = pd.to_numeric(raw_values, errors="coerce").fillna(0.0).clip(lower=0)
        source[f"{column} Operacao"] = values
        source[column] = values

    plate = source.get("PLACA", pd.Series("", index=source.index)).map(_normalize_plate_value)
    start = pd.to_datetime(source.get("Saida", pd.Series(pd.NaT, index=source.index)), errors="coerce")
    stop = pd.to_datetime(source.get("Retorno", pd.Series(pd.NaT, index=source.index)), errors="coerce")
    route_ids = source.get("Rota ID", pd.Series("", index=source.index)).astype("string").fillna("")
    valid = plate.notna() & plate.astype("string").ne("") & start.notna() & stop.notna() & route_ids.ne("")
    source["Rotas na Operacao"] = 1.0
    if valid.any():
        keys = pd.DataFrame(
            {"_Placa": plate.loc[valid], "_Saida": start.loc[valid], "_Retorno": stop.loc[valid], "_Rota ID": route_ids.loc[valid]},
            index=source.index[valid],
        )
        divisor = keys.groupby(["_Placa", "_Saida", "_Retorno"])["_Rota ID"].transform("nunique").clip(lower=1)
        source.loc[valid, "Rotas na Operacao"] = divisor.astype(float)

    divisor = pd.to_numeric(source["Rotas na Operacao"], errors="coerce").fillna(1.0).clip(lower=1.0)
    for column in ("Horas Trabalhadas", "Tempo Viagem Horas", "Dias Rota"):
        source[column] = source[f"{column} Operacao"].div(divisor).fillna(0.0)
    return source


def _route_metric_source(routes: pd.DataFrame, deliveries: pd.DataFrame) -> pd.DataFrame:
    source = routes.copy()
    if source.empty:
        return source

    numeric_columns = [
        "Entregas",
        "Peso Carga",
        "KM Rodados",
        "Tempo Viagem Horas",
        "Horas Trabalhadas",
        "Dias Rota",
    ]
    for column in numeric_columns:
        if column not in source.columns:
            source[column] = 0.0
        source[column] = pd.to_numeric(source[column], errors="coerce").fillna(0.0).clip(lower=0)

    source = _allocate_shared_route_time(source)

    if not deliveries.empty and "Rota ID" in deliveries.columns:
        delivery_source = deliveries.copy()
        delivery_source["Peso Pedido"] = pd.to_numeric(
            delivery_source.get("Peso Pedido"), errors="coerce"
        ).fillna(0.0).clip(lower=0)
        delivery_source["Valor Nota"] = pd.to_numeric(
            delivery_source.get("Valor Nota"), errors="coerce"
        ).fillna(0.0).clip(lower=0)
        delivery_stats = delivery_source.groupby("Rota ID", as_index=False).agg(
            **{
                "_Entregas Reais": ("Entrega ID", "nunique"),
                "_Peso Real": ("Peso Pedido", "sum"),
                "Valor Entregas": ("Valor Nota", "sum"),
            }
        )
        source = source.merge(delivery_stats, on="Rota ID", how="left")
        source["Entregas"] = source["_Entregas Reais"].fillna(source["Entregas"])
        source["Peso Carga"] = source["_Peso Real"].fillna(source["Peso Carga"])
        source["Valor Entregas"] = source["Valor Entregas"].fillna(0.0)
    else:
        source["Valor Entregas"] = 0.0

    source["_Entrega Hora"] = source["Entregas"].div(source["Horas Trabalhadas"].replace(0, pd.NA)).fillna(0.0)
    source["_Ton Hora"] = (source["Peso Carga"] / 1000.0).div(
        source["Horas Trabalhadas"].replace(0, pd.NA)
    ).fillna(0.0)
    source["_KM Dia"] = source["KM Rodados"].div(source["Dias Rota"].replace(0, pd.NA)).fillna(0.0)
    source["_Entrega KM"] = source["Entregas"].div(source["KM Rodados"].replace(0, pd.NA)).fillna(0.0)
    source["_Kg KM"] = source["Peso Carga"].div(source["KM Rodados"].replace(0, pd.NA)).fillna(0.0)
    source["_Horas Entrega"] = source["Horas Trabalhadas"].div(source["Entregas"].replace(0, pd.NA)).fillna(0.0)
    own_fleet = ~source.get("Categoria", pd.Series("", index=source.index)).map(_normalize_category_value).eq("Freteiro")
    quality_parts = pd.DataFrame(
        {
            "dates": source.get("Saida", pd.Series(pd.NaT, index=source.index)).notna()
            & source.get("Retorno", pd.Series(pd.NaT, index=source.index)).notna(),
            "travel": source["Tempo Viagem Horas"].gt(0),
            "work": source["Horas Trabalhadas"].gt(0),
            "distance": source["KM Rodados"].gt(0) | ~own_fleet,
            "driver": source.get("Motorista", pd.Series("", index=source.index))
            .astype("string")
            .fillna("")
            .str.strip()
            .ne(""),
        }
    )
    source["_Qualidade"] = quality_parts.mean(axis=1) * 100.0
    return source


def _route_performance_ranking(source: pd.DataFrame, column: str, *, route_mode: bool = False) -> pd.DataFrame:
    output_columns = [
        column,
        "Posicao",
        "Pontuacao",
        "Rotas",
        "Entregas",
        "Peso kg",
        "KM",
        "Tempo viagem",
        "Horas trabalhadas",
        "Dias",
        "Duracao media h",
        "Entregas por hora",
        "Toneladas por hora",
        "Entregas por KM",
        "Kg por KM",
        "Horas por entrega",
        "KM por dia",
        "Peso medio por rota kg",
        "Qualidade dos dados %",
        "Rotas diferentes",
    ]
    if source.empty or column not in source.columns:
        return pd.DataFrame(columns=output_columns)
    work = source[source[column].astype("string").fillna("").str.strip().ne("")].copy()
    if work.empty:
        return pd.DataFrame(columns=output_columns)

    grouped = work.groupby(column, as_index=False).agg(
        Rotas=("Rota ID", "nunique"),
        Entregas=("Entregas", "sum"),
        **{
            "Peso kg": ("Peso Carga", "sum"),
            "KM": ("KM Rodados", "sum"),
            "Tempo viagem": ("Tempo Viagem Horas", "sum"),
            "Horas trabalhadas": ("Horas Trabalhadas", "sum"),
            "Dias": ("Dias Rota", "sum"),
            "Qualidade soma": ("_Qualidade", "sum"),
            "Rotas diferentes": ("Rota", "nunique"),
        },
    )
    grouped["Duracao media h"] = grouped["Tempo viagem"].div(grouped["Rotas"].replace(0, pd.NA)).fillna(0.0)
    grouped["Entregas por hora"] = grouped["Entregas"].div(
        grouped["Horas trabalhadas"].replace(0, pd.NA)
    ).fillna(0.0)
    grouped["Toneladas por hora"] = (grouped["Peso kg"] / 1000.0).div(
        grouped["Horas trabalhadas"].replace(0, pd.NA)
    ).fillna(0.0)
    grouped["Entregas por KM"] = grouped["Entregas"].div(grouped["KM"].replace(0, pd.NA)).fillna(0.0)
    grouped["Kg por KM"] = grouped["Peso kg"].div(grouped["KM"].replace(0, pd.NA)).fillna(0.0)
    grouped["Horas por entrega"] = grouped["Horas trabalhadas"].div(
        grouped["Entregas"].replace(0, pd.NA)
    ).fillna(0.0)
    grouped["KM por dia"] = grouped["KM"].div(grouped["Dias"].replace(0, pd.NA)).fillna(0.0)
    grouped["Peso medio por rota kg"] = grouped["Peso kg"].div(grouped["Rotas"].replace(0, pd.NA)).fillna(0.0)
    grouped["Qualidade dos dados %"] = grouped["Qualidade soma"].div(grouped["Rotas"].replace(0, pd.NA)).fillna(0.0)

    deliveries_rank = grouped["Entregas por hora"].rank(method="average", pct=True).fillna(0.0) * 100.0
    weight_rank = grouped["Toneladas por hora"].rank(method="average", pct=True).fillna(0.0) * 100.0
    if route_mode:
        grouped["Pontuacao"] = (
            deliveries_rank * 0.4
            + weight_rank * 0.4
            + grouped["Qualidade dos dados %"] * 0.2
        )
    else:
        max_routes = max(float(grouped["Rotas"].max()), 1.0)
        max_diversity = max(float(grouped["Rotas diferentes"].max()), 1.0)
        volume_score = (grouped["Rotas"] / max_routes).pow(0.5) * 100.0
        diversity_score = (grouped["Rotas diferentes"] / max_diversity).pow(0.5) * 100.0
        grouped["Pontuacao"] = (
            deliveries_rank * 0.3
            + weight_rank * 0.3
            + volume_score * 0.2
            + diversity_score * 0.1
            + grouped["Qualidade dos dados %"] * 0.1
        )
    grouped["Pontuacao"] = grouped["Pontuacao"].clip(lower=0, upper=100).round(1)
    grouped = grouped.sort_values(
        ["Pontuacao", "Rotas", "Entregas"], ascending=[False, False, False]
    ).reset_index(drop=True)
    grouped["Posicao"] = grouped.index + 1
    numeric_rounding = {
        "Peso kg": 3,
        "KM": 2,
        "Tempo viagem": 2,
        "Horas trabalhadas": 2,
        "Dias": 0,
        "Duracao media h": 2,
        "Entregas por hora": 3,
        "Toneladas por hora": 3,
        "Entregas por KM": 4,
        "Kg por KM": 3,
        "Horas por entrega": 3,
        "KM por dia": 2,
        "Peso medio por rota kg": 2,
        "Qualidade dos dados %": 1,
    }
    for name, decimals in numeric_rounding.items():
        grouped[name] = pd.to_numeric(grouped[name], errors="coerce").fillna(0.0).round(decimals)
    return grouped[[column, *[name for name in output_columns if name != column]]]


def _route_collaborator_ranking(source: pd.DataFrame) -> pd.DataFrame:
    pieces: list[pd.DataFrame] = []
    for column, role in (("Motorista", "Motorista"), ("Ajudante", "Ajudante")):
        if column not in source.columns:
            continue
        part = source.copy()
        part["Colaborador"] = part[column].astype("string").fillna("").str.strip()
        part = part.loc[part["Colaborador"].ne("")].copy()
        if not part.empty:
            part["Função"] = role
            pieces.append(part)
    if not pieces:
        return pd.DataFrame(columns=["Colaborador", "Função", "Posicao", "Pontuacao"])

    expanded = pd.concat(pieces, ignore_index=True)
    role_map = (
        expanded.groupby("Colaborador")["Função"]
        .agg(lambda values: " / ".join(sorted(set(values))))
        .to_dict()
    )
    # Se uma pessoa aparecer como motorista e ajudante na mesma rota, a rota é
    # contada uma única vez, mas ambas as funções continuam visíveis.
    metrics = expanded.drop_duplicates(["Rota ID", "Colaborador"])
    ranking = _route_performance_ranking(metrics, "Colaborador")
    if ranking.empty:
        return ranking.assign(**{"Função": pd.Series(dtype="string")})
    ranking.insert(1, "Função", ranking["Colaborador"].map(role_map).fillna(""))
    return ranking


def _route_collaborator_daily_alerts(
    source: pd.DataFrame,
    *,
    minimum_hours: float = 9.0,
) -> pd.DataFrame:
    """Aponta colaboradores com jornada diária positiva abaixo do mínimo."""
    columns = [
        "Data", "Colaborador", "Função", "Horas cumpridas", "Horas faltantes",
        "Rotas", "Placas", "Cargas", "Quantidade de rotas",
    ]
    if source.empty:
        return pd.DataFrame(columns=columns)

    def text_value(value: object) -> str:
        try:
            if pd.isna(value):
                return ""
        except (TypeError, ValueError):
            pass
        return str(value or "").strip()

    occurrences: list[dict] = []
    for _, route in source.iterrows():
        intervals: list[tuple[pd.Timestamp, pd.Timestamp]] = []
        raw_journeys = route.get("Jornadas")
        journeys: list[dict] = []
        if isinstance(raw_journeys, list):
            journeys = raw_journeys
        elif isinstance(raw_journeys, str) and raw_journeys.strip():
            try:
                parsed = json.loads(raw_journeys)
                journeys = parsed if isinstance(parsed, list) else []
            except (TypeError, ValueError, json.JSONDecodeError):
                journeys = []
        for journey in journeys:
            start = pd.to_datetime(journey.get("saida"), errors="coerce")
            stop = pd.to_datetime(journey.get("parada"), errors="coerce")
            if pd.notna(start) and pd.notna(stop) and stop > start and start.date() == stop.date():
                intervals.append((start, stop))

        if not intervals:
            start = pd.to_datetime(route.get("Saida"), errors="coerce")
            stop = pd.to_datetime(route.get("Retorno"), errors="coerce")
            if pd.notna(start) and pd.notna(stop) and stop > start and start.date() == stop.date():
                intervals.append((start, stop))

        if not intervals:
            route_day = pd.to_datetime(route.get("Data"), errors="coerce")
            hours = pd.to_numeric(pd.Series([route.get("Horas Trabalhadas")]), errors="coerce").iloc[0]
            if pd.notna(route_day) and pd.notna(hours) and 0 < float(hours) <= 24:
                start = route_day.normalize()
                intervals.append((start, start + pd.Timedelta(hours=float(hours))))

        for column, role in (("Motorista", "Motorista"), ("Ajudante", "Ajudante")):
            collaborator = text_value(route.get(column))
            if not collaborator:
                continue
            for start, stop in intervals:
                occurrences.append(
                    {
                        "Data": start.normalize(),
                        "Colaborador": collaborator,
                        "Função": role,
                        "Inicio": start,
                        "Fim": stop,
                        "Rota": text_value(route.get("Rota")),
                        "PLACA": text_value(route.get("PLACA")),
                        "Carga": text_value(route.get("Carga")),
                        "Rota ID": text_value(route.get("Rota ID")),
                    }
                )
    if not occurrences:
        return pd.DataFrame(columns=columns)

    rows: list[dict] = []
    occurrences_df = pd.DataFrame(occurrences)
    for (day, collaborator), group in occurrences_df.groupby(["Data", "Colaborador"], sort=False):
        merged: list[list[pd.Timestamp]] = []
        for start, stop in sorted(zip(group["Inicio"], group["Fim"]), key=lambda item: item[0]):
            if not merged or start > merged[-1][1]:
                merged.append([start, stop])
            elif stop > merged[-1][1]:
                merged[-1][1] = stop
        worked_hours = sum((stop - start).total_seconds() / 3600.0 for start, stop in merged)
        if worked_hours <= 0 or worked_hours >= minimum_hours:
            continue

        def joined_values(column: str) -> str:
            values = {str(value).strip() for value in group[column] if str(value).strip()}
            return " • ".join(sorted(values, key=str.casefold))

        rows.append(
            {
                "Data": day,
                "Colaborador": collaborator,
                "Função": joined_values("Função"),
                "Horas cumpridas": round(worked_hours, 2),
                "Horas faltantes": round(minimum_hours - worked_hours, 2),
                "Rotas": joined_values("Rota"),
                "Placas": joined_values("PLACA"),
                "Cargas": joined_values("Carga"),
                "Quantidade de rotas": int(group["Rota ID"].replace("", pd.NA).nunique()),
            }
        )
    if not rows:
        return pd.DataFrame(columns=columns)
    return pd.DataFrame(rows, columns=columns).sort_values(
        ["Data", "Horas cumpridas", "Colaborador"], ascending=[False, True, True]
    ).reset_index(drop=True)


def _route_calendar_days(routes: pd.DataFrame) -> pd.DataFrame:
    columns = ["Rota ID", "Data", "Mes", "Rota", "PLACA", "Motorista", "Ajudante", "Categoria"]
    rows: list[dict] = []
    for _, route in routes.iterrows():
        start = pd.to_datetime(route.get("Saida"), errors="coerce")
        end = pd.to_datetime(route.get("Retorno"), errors="coerce")
        if pd.isna(start):
            start = pd.to_datetime(route.get("Data"), errors="coerce")
        if pd.isna(end):
            end = start
        if pd.isna(start) or pd.isna(end):
            continue
        for day in pd.date_range(start.normalize(), end.normalize(), freq="D"):
            rows.append(
                {
                    "Rota ID": route.get("Rota ID"),
                    "Data": day.normalize(),
                    "Mes": day.to_period("M").strftime("%Y-%m"),
                    "Rota": route.get("Rota"),
                    "PLACA": route.get("PLACA"),
                    "Motorista": route.get("Motorista"),
                    "Ajudante": route.get("Ajudante"),
                    "Categoria": route.get("Categoria"),
                }
            )
    return pd.DataFrame(rows, columns=columns)


def _route_text_value(value: object) -> str:
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value or "").strip()


def _collaborator_first_two_name_key(value: object) -> str:
    """Chave conservadora para reconhecer abreviações pelo primeiro e segundo nome."""
    tokens = re.findall(r"[a-z0-9]+", _collaborator_name_key(value))
    return " ".join(tokens[:2]) if len(tokens) >= 2 else ""


def _legacy_route_hotel_allocations(
    hotels: pd.DataFrame,
    route_days: pd.DataFrame,
) -> tuple[pd.DataFrame, list[dict]]:
    """Método anterior: divide a reserva entre todas as rotas compatíveis."""
    columns = ["Rota ID", "Valor Alocado", "Hotel ID"]
    if hotels.empty or route_days.empty or not {"Data", "Valor"}.issubset(hotels.columns):
        return pd.DataFrame(columns=columns), []
    hotel_rows = hotels.copy().reset_index(drop=True)
    hotel_rows["Data"] = pd.to_datetime(hotel_rows["Data"], errors="coerce").dt.normalize()
    hotel_rows["Valor"] = pd.to_numeric(hotel_rows["Valor"], errors="coerce").fillna(0.0).clip(lower=0)
    hotel_rows["Hotel ID"] = hotel_rows.index.astype(str)
    hotel_driver = hotel_rows["Motorista"] if "Motorista" in hotel_rows.columns else pd.Series("", index=hotel_rows.index)
    hotel_helper = hotel_rows["Ajudante"] if "Ajudante" in hotel_rows.columns else pd.Series("", index=hotel_rows.index)
    hotel_rows["_Motorista"] = hotel_driver.astype("string").fillna("").map(
        _collaborator_name_key
    )
    hotel_rows["_Ajudante"] = hotel_helper.astype("string").fillna("").map(
        _collaborator_name_key
    )
    day_names = route_days.copy()
    day_names["Data"] = pd.to_datetime(day_names["Data"], errors="coerce").dt.normalize()
    day_names["_Motorista Rota"] = day_names["Motorista"].astype("string").fillna("").map(
        _collaborator_name_key
    )
    route_helper = day_names["Ajudante"] if "Ajudante" in day_names.columns else pd.Series("", index=day_names.index)
    day_names["_Ajudante Rota"] = route_helper.astype("string").fillna("").map(
        _collaborator_name_key
    )
    matches = hotel_rows.merge(day_names, on="Data", how="inner", suffixes=(" Hotel", " Rota"))
    matches = matches.loc[
        (
            matches["_Motorista Rota"].ne("")
            & (
                matches["_Motorista Rota"].eq(matches["_Motorista"])
                | matches["_Motorista Rota"].eq(matches["_Ajudante"])
            )
        )
        | (
            matches["_Ajudante Rota"].ne("")
            & (
                matches["_Ajudante Rota"].eq(matches["_Motorista"])
                | matches["_Ajudante Rota"].eq(matches["_Ajudante"])
            )
        )
    ].copy()
    if matches.empty:
        return pd.DataFrame(columns=columns), []
    matches["_Divisor"] = matches.groupby("Hotel ID")["Rota ID"].transform("nunique").clip(lower=1)
    matches["Valor Alocado"] = matches["Valor"] / matches["_Divisor"]
    audit = [
        {
            "Data": row.get("Data"),
            "Hotel": row.get("Hotel"),
            "Cidade": row.get("Cidade"),
            "Nome do hotel": _route_text_value(row.get("Motorista Hotel")) or _route_text_value(row.get("Ajudante Hotel")),
            "Rota ID": row.get("Rota ID"),
            "Rota": row.get("Rota"),
            "PLACA": row.get("PLACA"),
            "Valor atribuído": row.get("Valor Alocado"),
            "Critério": "Método anterior: valor dividido entre rotas compatíveis",
            "Candidatas": int(row.get("_Divisor") or 1),
            "Status": "Vinculado",
        }
        for _, row in matches.iterrows()
    ]
    return matches[["Rota ID", "Valor Alocado", "Hotel ID"]].copy(), audit


def _route_hotel_allocations_by_person_day(
    hotels: pd.DataFrame,
    route_days: pd.DataFrame,
) -> tuple[pd.DataFrame, list[dict]]:
    """Vincula cada hospedagem a uma única rota pela data e pelos colaboradores."""
    allocation_columns = ["Rota ID", "Valor Alocado", "Hotel ID"]
    if hotels.empty or route_days.empty or not {"Data", "Valor"}.issubset(hotels.columns):
        return pd.DataFrame(columns=allocation_columns), []

    days = route_days.copy()
    days["Data"] = pd.to_datetime(days["Data"], errors="coerce").dt.normalize()
    route_driver = days["Motorista"] if "Motorista" in days.columns else pd.Series("", index=days.index)
    route_helper = days["Ajudante"] if "Ajudante" in days.columns else pd.Series("", index=days.index)
    days["_Motorista"] = route_driver.astype("string").fillna("").map(
        _collaborator_name_key
    )
    days["_Ajudante"] = route_helper.astype("string").fillna("").map(
        _collaborator_name_key
    )
    days["_Motorista Curto"] = route_driver.astype("string").fillna("").map(
        _collaborator_first_two_name_key
    )
    days["_Ajudante Curto"] = route_helper.astype("string").fillna("").map(
        _collaborator_first_two_name_key
    )
    route_stats = days.groupby("Rota ID")["Data"].agg(["nunique", "max"]).rename(
        columns={"nunique": "_Dias Rota", "max": "_Ultimo Dia"}
    )
    days = days.merge(route_stats, left_on="Rota ID", right_index=True, how="left")

    hotel_rows = hotels.copy().reset_index(drop=True)
    hotel_rows["Data"] = pd.to_datetime(hotel_rows["Data"], errors="coerce").dt.normalize()
    hotel_rows["Valor"] = pd.to_numeric(hotel_rows["Valor"], errors="coerce").fillna(0.0).clip(lower=0)
    hotel_rows["Hotel ID"] = [
        _route_text_value(value) if _route_text_value(value) else f"linha-{index}"
        for index, value in enumerate(hotel_rows.get("Reserva ID", pd.Series(index=hotel_rows.index, dtype=object)))
    ]

    allocations: list[dict] = []
    audit: list[dict] = []
    for _, hotel in hotel_rows.iterrows():
        hotel_people = {
            role: _collaborator_name_key(hotel.get(column))
            for role, column in (("Motorista", "Motorista"), ("Ajudante", "Ajudante"))
            if _collaborator_name_key(hotel.get(column))
        }
        base_audit = {
            "Data": hotel.get("Data"),
            "Hotel": hotel.get("Hotel"),
            "Cidade": hotel.get("Cidade"),
            "Motorista hotel": hotel.get("Motorista"),
            "Ajudante hotel": hotel.get("Ajudante"),
            "Valor atribuído": float(hotel.get("Valor") or 0.0),
        }
        if pd.isna(hotel.get("Data")) or not hotel_people:
            audit.append(
                {
                    **base_audit,
                    "Rota ID": "", "Rota": "", "PLACA": "", "Nome encontrado": "",
                    "Critério": "Hotel sem data ou sem colaborador informado",
                    "Candidatas": 0, "Status": "Sem vínculo",
                }
            )
            continue

        candidates = days.loc[days["Data"].eq(hotel.get("Data"))].copy()
        short_to_full: dict[str, set[str]] = defaultdict(set)
        for _, candidate in candidates.iterrows():
            for role in ("Motorista", "Ajudante"):
                short_key = str(candidate.get(f"_{role} Curto") or "")
                full_key = str(candidate.get(f"_{role}") or "")
                if short_key and full_key:
                    short_to_full[short_key].add(full_key)

        scored: list[tuple[tuple[int, int, int, int, int], str, pd.Series, list[str], bool]] = []
        for _, route in candidates.iterrows():
            route_people = {
                "Motorista": str(route.get("_Motorista") or ""),
                "Ajudante": str(route.get("_Ajudante") or ""),
            }
            route_short_people = {
                "Motorista": str(route.get("_Motorista Curto") or ""),
                "Ajudante": str(route.get("_Ajudante Curto") or ""),
            }
            matched_people: set[str] = set()
            exact_people: set[str] = set()
            same_role = 0
            inferred_match = False
            found_names: set[str] = set()
            for hotel_role, hotel_person in hotel_people.items():
                exact_roles = [
                    route_role for route_role, route_person in route_people.items()
                    if hotel_person and hotel_person == route_person
                ]
                hotel_short = _collaborator_first_two_name_key(hotel.get(hotel_role))
                inferred_roles = [
                    route_role for route_role, route_short in route_short_people.items()
                    if hotel_short
                    and hotel_short == route_short
                    and len(short_to_full.get(hotel_short, set())) == 1
                ]
                matched_roles = exact_roles or inferred_roles
                if not matched_roles:
                    continue
                selected_role = hotel_role if hotel_role in matched_roles else matched_roles[0]
                matched_people.add(hotel_person)
                if exact_roles:
                    exact_people.add(hotel_person)
                else:
                    inferred_match = True
                if selected_role == hotel_role:
                    same_role += 1
                found_name = _route_text_value(route.get(selected_role))
                if found_name:
                    found_names.add(found_name)
            if not matched_people:
                continue
            route_days_count = int(route.get("_Dias Rota") or 1)
            has_next_day = int(pd.notna(route.get("_Ultimo Dia")) and hotel.get("Data") < route.get("_Ultimo Dia"))
            score = (len(matched_people), len(exact_people), same_role, has_next_day, route_days_count)
            scored.append(
                (
                    score,
                    _route_text_value(route.get("Rota ID")),
                    route,
                    sorted(found_names, key=str.casefold),
                    inferred_match,
                )
            )

        if not scored:
            audit.append(
                {
                    **base_audit,
                    "Rota ID": "", "Rota": "", "PLACA": "", "Nome encontrado": "",
                    "Critério": "Nenhuma rota no mesmo dia com nome completo ou dois primeiros nomes identificáveis",
                    "Candidatas": 0, "Status": "Sem vínculo",
                }
            )
            continue

        scored.sort(key=lambda item: (tuple(-value for value in item[0]), item[1]))
        best_score, _, selected, found_names, inferred_match = scored[0]
        candidate_count = len(scored)
        if best_score[0] >= 2:
            criterion = "Data + dupla encontrada na rota"
        elif best_score[2] >= 1:
            criterion = "Data + colaborador encontrado na mesma função"
        else:
            criterion = "Data + colaborador encontrado como motorista ou ajudante"
        if inferred_match:
            criterion += "; nome completo concluído pelos dois primeiros nomes"
        if candidate_count > 1:
            criterion += "; escolhida a melhor correspondência, priorizando rota com pernoite/mais dias"

        route_id = _route_text_value(selected.get("Rota ID"))
        value = float(hotel.get("Valor") or 0.0)
        allocations.append({"Rota ID": route_id, "Valor Alocado": value, "Hotel ID": hotel.get("Hotel ID")})
        audit.append(
            {
                **base_audit,
                "Rota ID": route_id,
                "Rota": selected.get("Rota"),
                "PLACA": selected.get("PLACA"),
                "Nome encontrado": " / ".join(found_names),
                "Critério": criterion,
                "Candidatas": candidate_count,
                "Status": "Vinculado",
            }
        )
    return pd.DataFrame(allocations, columns=allocation_columns), audit


def _historical_plate_fuel_rates(
    fuel_rows: pd.DataFrame,
    km_rows: pd.DataFrame,
    *,
    cutoff: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Calcula combustível histórico por KM de cada placa até a data de corte."""
    columns = ["PLACA", "Combustivel Historico", "KM Historico", "Combustivel R$/km"]
    if cutoff is None:
        cutoff = pd.Timestamp.now(tz="America/Sao_Paulo").tz_localize(None).normalize()
    else:
        cutoff = pd.to_datetime(cutoff, errors="coerce")
        if pd.isna(cutoff):
            cutoff = pd.Timestamp.now(tz="America/Sao_Paulo").tz_localize(None).normalize()
        if getattr(cutoff, "tzinfo", None) is not None:
            cutoff = cutoff.tz_localize(None)
        cutoff = cutoff.normalize()
    cutoff_month = cutoff.to_period("M").strftime("%Y-%m")

    if fuel_rows.empty or not {"PLACA", "Custo"}.issubset(fuel_rows.columns):
        fuel = pd.DataFrame(columns=["PLACA", "Combustivel Historico"])
    else:
        fuel = fuel_rows.copy()
        fuel["PLACA"] = _normalize_plate_series(fuel["PLACA"])
        fuel["Custo"] = pd.to_numeric(fuel["Custo"], errors="coerce").fillna(0.0).clip(lower=0)
        if "Data" in fuel.columns:
            fuel_dates = pd.to_datetime(fuel["Data"], errors="coerce").dt.normalize()
            fuel = fuel.loc[fuel_dates.notna() & fuel_dates.le(cutoff)].copy()
        elif "Mes" in fuel.columns:
            _normalize_mes(fuel)
            fuel_months = fuel["Mes"].astype("string").fillna("")
            fuel = fuel.loc[fuel_months.ne("") & fuel_months.le(cutoff_month)].copy()
        else:
            fuel = fuel.iloc[0:0].copy()
        fuel = (
            fuel.dropna(subset=["PLACA"])
            .groupby("PLACA", as_index=False)["Custo"]
            .sum()
            .rename(columns={"Custo": "Combustivel Historico"})
        )

    if km_rows.empty or not {"PLACA", "Km Rodados"}.issubset(km_rows.columns):
        mileage = pd.DataFrame(columns=["PLACA", "KM Historico"])
    else:
        mileage = km_rows.copy()
        mileage["PLACA"] = _normalize_plate_series(mileage["PLACA"])
        mileage["Km Rodados"] = pd.to_numeric(
            mileage["Km Rodados"], errors="coerce"
        ).fillna(0.0).clip(lower=0)
        _normalize_mes(mileage)
        mileage_months = mileage["Mes"].astype("string").fillna("")
        mileage = mileage.loc[mileage_months.ne("") & mileage_months.le(cutoff_month)].copy()
        mileage = (
            mileage.dropna(subset=["PLACA"])
            .groupby("PLACA", as_index=False)["Km Rodados"]
            .sum()
            .rename(columns={"Km Rodados": "KM Historico"})
        )

    rates = fuel.merge(mileage, on="PLACA", how="outer")
    if rates.empty:
        return pd.DataFrame(columns=columns)
    rates["Combustivel Historico"] = pd.to_numeric(
        rates["Combustivel Historico"], errors="coerce"
    ).fillna(0.0)
    rates["KM Historico"] = pd.to_numeric(rates["KM Historico"], errors="coerce").fillna(0.0)
    rates["Combustivel R$/km"] = rates["Combustivel Historico"].div(
        rates["KM Historico"].replace(0, pd.NA)
    )
    return rates[columns].sort_values("PLACA").reset_index(drop=True)


def _route_fuel_costs_from_history(
    route_rows: pd.DataFrame,
    fuel_rates: pd.DataFrame,
) -> tuple[pd.DataFrame, list[str]]:
    """Aplica a taxa histórica da placa aos KM reais de cada rota."""
    if route_rows.empty:
        return route_rows.copy(), []
    work = route_rows.copy()
    km_column = "Km Rodados" if "Km Rodados" in work.columns else "KM Rodados"
    if not {"PLACA", km_column}.issubset(work.columns):
        work["Custo"] = 0.0
        return work, ["Rotas sem placa ou KM para calcular o combustivel historico."]
    work["PLACA"] = _normalize_plate_series(work["PLACA"])
    work[km_column] = pd.to_numeric(work[km_column], errors="coerce").fillna(0.0).clip(lower=0)
    rate_columns = [
        "PLACA", "Combustivel Historico", "KM Historico", "Combustivel R$/km",
    ]
    available_rates = fuel_rates[
        [column for column in rate_columns if column in fuel_rates.columns]
    ].copy() if not fuel_rates.empty else pd.DataFrame(columns=rate_columns)
    work = work.merge(available_rates, on="PLACA", how="left")
    work["Custo"] = (
        pd.to_numeric(work.get("Combustivel R$/km"), errors="coerce").fillna(0.0)
        * work[km_column]
    )
    work["Criterio Rota"] = "custo historico de combustivel da placa por KM x KM da rota"
    missing = work.loc[
        work[km_column].gt(0)
        & pd.to_numeric(work.get("Combustivel R$/km"), errors="coerce").isna(),
        "PLACA",
    ].dropna().astype("string").drop_duplicates().tolist()
    warnings = []
    if missing:
        warnings.append(
            "Sem historico completo de combustivel e KM para as placas: "
            + ", ".join(sorted(missing))
            + "."
        )
    return work, warnings


def _route_cost_breakdown(
    all_completed_routes: pd.DataFrame,
    selected_routes: pd.DataFrame,
    deliveries: pd.DataFrame,
    staff_costs: dict[str, object] | None = None,
) -> dict:
    staff_costs = staff_costs or {}
    include_staff_dailies = bool(staff_costs.get("include_dailies", True))
    include_staff_salaries = bool(staff_costs.get("include_salaries", False))
    driver_local_daily = max(float(staff_costs.get("driver_local_daily", ROUTE_STAFF_LOCAL_DAILY_RATE) or 0.0), 0.0)
    helper_local_daily = max(float(staff_costs.get("helper_local_daily", ROUTE_STAFF_LOCAL_DAILY_RATE) or 0.0), 0.0)
    driver_other_daily = max(float(staff_costs.get("driver_other_daily", ROUTE_STAFF_OTHER_DAILY_RATE) or 0.0), 0.0)
    helper_other_daily = max(float(staff_costs.get("helper_other_daily", ROUTE_STAFF_OTHER_DAILY_RATE) or 0.0), 0.0)
    driver_hourly_rate = max(float(staff_costs.get("driver_hourly_rate", 0.0) or 0.0), 0.0)
    helper_hourly_rate = max(float(staff_costs.get("helper_hourly_rate", 0.0) or 0.0), 0.0)
    empty = {
        "rotas": [],
        "mensal": [],
        "total_custo": 0.0,
        "total_ganho": 0.0,
        "percentual_custo": None,
        "resultado": 0.0,
        "avisos": [],
        "hotel_vinculos": [],
        "hoteis_sem_vinculo": 0,
        "metodo_hotel": "legado_rateado" if USE_LEGACY_ROUTE_HOTEL_ALLOCATION else "nome_data_rota_especifica",
        "metodo_manutencao": "media_mensal_diaria_por_placa",
    }
    if selected_routes.empty:
        return empty

    all_days = _route_calendar_days(all_completed_routes)
    selected_ids = set(selected_routes["Rota ID"].astype("string").tolist())
    selected_days = all_days[all_days["Rota ID"].astype("string").isin(selected_ids)].copy()
    if selected_days.empty:
        return empty

    route_meta = selected_routes.set_index("Rota ID")
    shared_time_routes = _allocate_shared_route_time(selected_routes)
    operation_divisor_by_route = {
        str(route_id): max(float(value or 1.0), 1.0)
        for route_id, value in zip(
            shared_time_routes.get("Rota ID", pd.Series(dtype="string")),
            shared_time_routes.get("Rotas na Operacao", pd.Series(dtype="float64")),
        )
    }
    cost_parts: dict[str, defaultdict[str, float]] = {
        str(route_id): defaultdict(float) for route_id in selected_ids
    }

    def add_cost(route_id: object, name: str, value: object) -> None:
        key = str(route_id)
        number = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
        if key in cost_parts and pd.notna(number):
            cost_parts[key][name] += max(float(number), 0.0)

    active_months = set(all_days["Mes"].astype("string").tolist())

    def period_rows(frame: pd.DataFrame) -> pd.DataFrame:
        if frame.empty or "Mes" not in frame.columns:
            return frame
        months = frame["Mes"].astype("string").fillna("").str.strip()
        return frame.loc[months.isin(active_months)].copy()

    # No primeiro acesso do processo, cada uma destas fontes pode exigir uma
    # ida ao Neon. Carrega-las em paralelo reduz bastante o tempo em que a
    # Visao geral fica vazia aguardando combustivel, manutencao, pedagio,
    # cadastro de freteiros e hoteis em sequencia.
    def load_fuel_sources() -> tuple[pd.DataFrame, pd.DataFrame]:
        fuel = _ranking_filter_valid_plates(load_combustivel())
        mileage = _ranking_filter_valid_plates(_apply_plate_categories(load_combustivel_km()))
        return fuel, mileage

    source_loaders = {
        "fuel": load_fuel_sources,
        "maintenance": lambda: _ranking_filter_valid_plates(load_manutencao()),
        "tolls": lambda: _ranking_filter_valid_plates(load_pedagio()),
        "freighter_rates": _ranking_freighter_daily_rates,
        "hotels": load_hoteis,
    }
    cost_sources: dict[str, object] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(source_loaders)) as pool:
        future_sources = {
            pool.submit(loader): name for name, loader in source_loaders.items()
        }
        for future in concurrent.futures.as_completed(future_sources):
            name = future_sources[future]
            try:
                cost_sources[name] = future.result()
            except Exception:
                cost_sources[name] = None

    fuel_rate_by_route: dict[str, float] = {}
    fuel_history_cost_by_route: dict[str, float] = {}
    fuel_history_km_by_route: dict[str, float] = {}
    fuel_warnings: list[str] = []
    try:
        fuel_history, mileage_history = cost_sources["fuel"]
        fuel_rates = _historical_plate_fuel_rates(fuel_history, mileage_history)
        rates_by_plate = fuel_rates.set_index("PLACA").to_dict("index") if not fuel_rates.empty else {}
        missing_rate_plates: set[str] = set()
        missing_fuel_plates: set[str] = set()
        missing_route_km = 0
        for _, route in selected_routes.iterrows():
            route_id = str(route.get("Rota ID") or "")
            normalized_plate = _normalize_plate_value(route.get("PLACA"))
            plate = "" if pd.isna(normalized_plate) else str(normalized_plate).strip()
            route_km = pd.to_numeric(pd.Series([route.get("KM Rodados")]), errors="coerce").iloc[0]
            category = _normalize_category_value(route.get("Categoria"))
            if pd.isna(route_km) or float(route_km) <= 0:
                if category != "Freteiro":
                    missing_route_km += 1
                continue
            history = rates_by_plate.get(plate)
            if not history:
                missing_rate_plates.add(plate or "sem placa")
                continue
            rate = pd.to_numeric(
                pd.Series([history.get("Combustivel R$/km")]), errors="coerce"
            ).iloc[0]
            historical_cost = float(history.get("Combustivel Historico") or 0.0)
            historical_km = float(history.get("KM Historico") or 0.0)
            if historical_cost <= 0:
                missing_fuel_plates.add(plate or "sem placa")
                continue
            if pd.isna(rate) or float(rate) < 0:
                missing_rate_plates.add(plate or "sem placa")
                continue
            fuel_rate_by_route[route_id] = float(rate)
            fuel_history_cost_by_route[route_id] = historical_cost
            fuel_history_km_by_route[route_id] = historical_km
            add_cost(route_id, "Combustivel", float(rate) * float(route_km))
        if missing_route_km:
            fuel_warnings.append(
                f"{missing_route_km} rota(s) da frota propria ficaram sem custo de combustivel por nao possuir KM informado."
            )
        if missing_rate_plates:
            fuel_warnings.append(
                "Sem KM historico para calcular combustivel nas placas: "
                + ", ".join(sorted(missing_rate_plates))
                + "."
            )
        if missing_fuel_plates:
            fuel_warnings.append(
                "Sem custo historico de combustivel nas placas: "
                + ", ".join(sorted(missing_fuel_plates))
                + "."
            )
    except Exception:
        fuel_warnings = ["Combustivel historico por KM indisponivel para o calculo das rotas."]

    maintenance_daily_rate_by_plate_month: dict[tuple[str, str], float] = {}
    maintenance_daily_rate_by_route: dict[str, float] = {}

    def allocate_average_maintenance(frame: pd.DataFrame) -> None:
        """Rateia a media diaria da placa calculada dentro de cada mes."""
        nonlocal maintenance_daily_rate_by_plate_month, maintenance_daily_rate_by_route
        if frame.empty or not {"PLACA", "Custo"}.issubset(frame.columns):
            return

        maintenance_columns = [
            column for column in ["PLACA", "Custo", "Mes", "Data"] if column in frame.columns
        ]
        maintenance = frame[maintenance_columns].copy()
        maintenance["PLACA"] = maintenance["PLACA"].map(_normalize_plate_value)
        maintenance["PLACA"] = maintenance["PLACA"].astype("string").fillna("").str.strip()
        maintenance["Custo"] = (
            pd.to_numeric(maintenance["Custo"], errors="coerce").fillna(0.0).clip(lower=0)
        )
        maintenance["_Mes"] = (
            maintenance["Mes"].astype("string").fillna("").str.strip()
            if "Mes" in maintenance.columns
            else ""
        )
        if "Data" in maintenance.columns:
            month_from_date = (
                pd.to_datetime(maintenance["Data"], errors="coerce")
                .dt.to_period("M")
                .astype("string")
            )
            maintenance.loc[maintenance["_Mes"].eq(""), "_Mes"] = month_from_date
        maintenance = maintenance.loc[
            maintenance["PLACA"].ne("") & maintenance["_Mes"].ne("")
        ]
        if maintenance.empty:
            return

        route_days = all_days[["Rota ID", "Data", "Mes", "PLACA"]].copy()
        route_days["Data"] = pd.to_datetime(route_days["Data"], errors="coerce").dt.normalize()
        route_days["Mes"] = route_days["Mes"].astype("string").fillna("").str.strip()
        route_days["PLACA"] = route_days["PLACA"].map(_normalize_plate_value)
        route_days["PLACA"] = route_days["PLACA"].astype("string").fillna("").str.strip()
        route_days = route_days.dropna(subset=["Data"]).loc[
            route_days["PLACA"].ne("") & route_days["Mes"].ne("")
        ]
        route_days = route_days.drop_duplicates(["Rota ID", "Data", "PLACA"])
        if route_days.empty:
            return

        maintenance_totals = maintenance.groupby(["_Mes", "PLACA"])["Custo"].sum()
        active_days = (
            route_days.drop_duplicates(["Mes", "Data", "PLACA"])
            .groupby(["Mes", "PLACA"])["Data"]
            .nunique()
        )
        maintenance_daily_rate_by_plate_month = {
            (str(month), str(plate)): float(total) / float(active_days.loc[(month, plate)])
            for (month, plate), total in maintenance_totals.items()
            if (month, plate) in active_days.index and float(active_days.loc[(month, plate)]) > 0
        }
        if not maintenance_daily_rate_by_plate_month:
            return

        # A media pertence ao mes e ao dia da placa, nao a cada rota. Quando a
        # mesma placa aparece em mais de uma rota no dia, divide-se o valor
        # para nao duplicar o custo mensal.
        route_days["_Daily Average"] = [
            maintenance_daily_rate_by_plate_month.get((str(month), str(plate)), 0.0)
            for month, plate in zip(route_days["Mes"], route_days["PLACA"])
        ]
        maintenance_daily_rate_by_route = {
            str(route_id): float(value)
            for route_id, value in route_days.groupby("Rota ID")["_Daily Average"].mean().items()
        }
        route_days["_Divisor"] = (
            route_days.groupby(["Data", "PLACA"])["Rota ID"]
            .transform("nunique")
            .clip(lower=1)
        )
        route_days["_Allocated"] = route_days["_Daily Average"] / route_days["_Divisor"]
        for _, row in route_days.iterrows():
            add_cost(row.get("Rota ID"), "Manutencao", row.get("_Allocated"))

    def allocate_plate_day(frame: pd.DataFrame, part_name: str) -> None:
        if frame.empty or not {"Data", "PLACA", "Custo"}.issubset(frame.columns):
            return
        work = frame[["Data", "PLACA", "Custo"]].copy().reset_index(drop=True)
        work["Data"] = pd.to_datetime(work["Data"], errors="coerce").dt.normalize()
        work["PLACA"] = work["PLACA"].astype("string").fillna("").str.strip()
        work["Custo"] = pd.to_numeric(work["Custo"], errors="coerce").fillna(0.0).clip(lower=0)
        work["_Cost ID"] = work.index
        matches = work.merge(
            all_days[["Rota ID", "Data", "PLACA"]],
            on=["Data", "PLACA"],
            how="inner",
        )
        if matches.empty:
            return
        matches["_Divisor"] = matches.groupby("_Cost ID")["Rota ID"].transform("nunique").clip(lower=1)
        matches["_Allocated"] = matches["Custo"] / matches["_Divisor"]
        for _, row in matches.iterrows():
            add_cost(row.get("Rota ID"), part_name, row.get("_Allocated"))

    try:
        allocate_average_maintenance(period_rows(cost_sources["maintenance"]))
    except Exception:
        pass
    try:
        allocate_plate_day(period_rows(cost_sources["tolls"]), "Pedagio")
    except Exception:
        pass

    daily_rates = cost_sources.get("freighter_rates") or {}
    for _, row in selected_days.iterrows():
        if _normalize_category_value(row.get("Categoria")) == "Freteiro":
            divisor = operation_divisor_by_route.get(str(row.get("Rota ID")), 1.0)
            add_cost(
                row.get("Rota ID"),
                "Freteiro",
                daily_rates.get(str(row.get("PLACA") or "").strip(), 0.0) / divisor,
            )

    # Cada linha de selected_days representa um dia de uma rota concluída.
    # Frota própria recebe uma diária de motorista e uma de ajudante por dia.
    # No Freteiro, o motorista já está coberto pelo contrato: soma-se somente o ajudante.
    if include_staff_dailies:
        for _, row in selected_days.iterrows():
            divisor = operation_divisor_by_route.get(str(row.get("Rota ID")), 1.0)
            driver_daily = _route_staff_daily_rate(
                row.get("Rota"), local_rate=driver_local_daily, other_rate=driver_other_daily
            ) / divisor
            helper_daily = _route_staff_daily_rate(
                row.get("Rota"), local_rate=helper_local_daily, other_rate=helper_other_daily
            ) / divisor
            if _normalize_category_value(row.get("Categoria")) != "Freteiro":
                add_cost(row.get("Rota ID"), "Diaria Motorista", driver_daily)
            add_cost(row.get("Rota ID"), "Diaria Ajudante", helper_daily)

    if include_staff_salaries:
        for _, row in shared_time_routes.iterrows():
            hours = pd.to_numeric(pd.Series([row.get("Horas Trabalhadas")]), errors="coerce").iloc[0]
            if pd.isna(hours):
                hours = pd.to_numeric(pd.Series([row.get("Horas Operacao")]), errors="coerce").iloc[0]
            worked_hours = max(float(hours), 0.0) if pd.notna(hours) else 0.0
            if _normalize_category_value(row.get("Categoria")) != "Freteiro":
                add_cost(row.get("Rota ID"), "Salario Motorista", worked_hours * driver_hourly_rate)
            add_cost(row.get("Rota ID"), "Salario Ajudante", worked_hours * helper_hourly_rate)

    hotel_links: list[dict] = []
    unmatched_hotels = 0
    try:
        hotels = period_rows(cost_sources["hotels"])
        if not hotels.empty and {"Data", "Valor"}.issubset(hotels.columns):
            if USE_LEGACY_ROUTE_HOTEL_ALLOCATION:
                allocations, hotel_audit = _legacy_route_hotel_allocations(hotels, all_days)
            else:
                allocations, hotel_audit = _route_hotel_allocations_by_person_day(hotels, all_days)
            for _, allocation in allocations.iterrows():
                add_cost(allocation.get("Rota ID"), "Hoteis", allocation.get("Valor Alocado"))
            hotel_links = [
                row for row in hotel_audit
                if str(row.get("Rota ID") or "") in selected_ids
            ]
            unmatched_hotels = sum(1 for row in hotel_audit if row.get("Status") == "Sem vínculo")
    except Exception:
        pass

    gain_by_route: dict[str, float] = {}
    if not deliveries.empty and {"Rota ID", "Valor Nota"}.issubset(deliveries.columns):
        gains = deliveries.copy()
        gains["Valor Nota"] = pd.to_numeric(gains["Valor Nota"], errors="coerce").fillna(0.0).clip(lower=0)
        gain_by_route = {
            str(route_id): float(value or 0.0)
            for route_id, value in gains.groupby("Rota ID")["Valor Nota"].sum().items()
        }

    rows: list[dict] = []
    for route_id in selected_ids:
        route = route_meta.loc[route_id] if route_id in route_meta.index else pd.Series(dtype=object)
        parts = cost_parts.get(str(route_id), defaultdict(float))
        cost = sum(parts.values())
        gain = float(gain_by_route.get(str(route_id), 0.0) or 0.0)
        ratio = (cost / gain * 100.0) if gain > 0 else None
        rows.append(
            {
                "Rota ID": str(route_id),
                "Mes": str(route.get("Mes") or ""),
                "Data": route.get("Data"),
                "Rota": route.get("Rota"),
                "PLACA": route.get("PLACA"),
                "Motorista": route.get("Motorista"),
                "Ajudante": route.get("Ajudante"),
                "Combustivel": round(parts["Combustivel"], 2),
                "Combustivel R$/km": round(fuel_rate_by_route[str(route_id)], 4)
                if str(route_id) in fuel_rate_by_route
                else None,
                "Combustivel Historico": round(fuel_history_cost_by_route[str(route_id)], 2)
                if str(route_id) in fuel_history_cost_by_route
                else None,
                "KM Historico Combustivel": round(fuel_history_km_by_route[str(route_id)], 2)
                if str(route_id) in fuel_history_km_by_route
                else None,
                "Manutencao": round(parts["Manutencao"], 2),
                "Manutencao R$/dia": round(maintenance_daily_rate_by_route.get(str(route_id), 0.0), 2),
                "Pedagio": round(parts["Pedagio"], 2),
                "Hoteis": round(parts["Hoteis"], 2),
                "Salario Motorista": round(parts["Salario Motorista"], 2),
                "Salario Ajudante": round(parts["Salario Ajudante"], 2),
                "Salarios": round(parts["Salario Motorista"] + parts["Salario Ajudante"], 2),
                "Freteiro": round(parts["Freteiro"], 2),
                "Diaria Motorista": round(parts["Diaria Motorista"], 2),
                "Diaria Ajudante": round(parts["Diaria Ajudante"], 2),
                "Diarias Equipe": round(parts["Diaria Motorista"] + parts["Diaria Ajudante"], 2),
                "Custo total": round(cost, 2),
                "Ganho entregas": round(gain, 2),
                "Resultado": round(gain - cost, 2),
                "Custo sobre ganho %": round(ratio, 2) if ratio is not None else None,
            }
        )
    cost_df = pd.DataFrame(rows)
    if cost_df.empty:
        return empty
    monthly = cost_df.groupby("Mes", as_index=False).agg(
        **{
            "Custo total": ("Custo total", "sum"),
            "Ganho entregas": ("Ganho entregas", "sum"),
            "Resultado": ("Resultado", "sum"),
            "Rotas": ("Rota ID", "nunique"),
        }
    )
    monthly["Custo sobre ganho %"] = monthly["Custo total"].div(
        monthly["Ganho entregas"].replace(0, pd.NA)
    ).mul(100.0)
    total_cost = float(cost_df["Custo total"].sum())
    total_gain = float(cost_df["Ganho entregas"].sum())
    total_ratio = (total_cost / total_gain * 100.0) if total_gain > 0 else None
    return {
        "rotas": _route_records(
            cost_df.sort_values(["Custo sobre ganho %", "Custo total"], ascending=[False, False], na_position="first")
        ),
        "mensal": _route_records(monthly.sort_values("Mes")),
        "total_custo": round(total_cost, 2),
        "total_ganho": round(total_gain, 2),
        "percentual_custo": round(total_ratio, 2) if total_ratio is not None else None,
        "resultado": round(total_gain - total_cost, 2),
        "avisos": fuel_warnings,
        "hotel_vinculos": _route_records(pd.DataFrame(hotel_links)) if hotel_links else [],
        "hoteis_sem_vinculo": unmatched_hotels,
        "metodo_hotel": "legado_rateado" if USE_LEGACY_ROUTE_HOTEL_ALLOCATION else "nome_data_rota_especifica",
        "metodo_manutencao": "media_mensal_diaria_por_placa",
    }


def data_rotas(params: dict | None = None) -> dict:
    params = params or {}
    all_loaded_routes = load_rotas()
    deliveries = load_rota_entregas()
    all_routes = _completed_route_rows(all_loaded_routes)
    routes = all_routes.copy()
    completed_ids = set(all_routes.get("Rota ID", pd.Series(dtype="string")).astype("string").tolist())
    if not deliveries.empty and "Rota ID" in deliveries.columns:
        deliveries = deliveries[deliveries["Rota ID"].astype("string").isin(completed_ids)].copy()

    options = {
        "anos": _unique_years(all_routes),
        "meses": _unique_sorted(all_routes, "Mes"),
        "placas": _unique_sorted(all_routes, "PLACA"),
        "motoristas": _unique_sorted(all_routes, "Motorista"),
        "rotas": _unique_sorted(all_routes, "Rota"),
        "categorias": _unique_sorted(all_routes, "Categoria"),
        "data_min": _route_record_value(all_routes["Data"].min()) if not all_routes.empty else None,
        "data_max": _route_record_value(all_routes["Data"].max()) if not all_routes.empty else None,
    }
    if _truthy_param(params.get("somente_opcoes")):
        return options

    include_details_param = _param(params, "incluir_detalhes")
    include_details = True if include_details_param is None else _truthy_param(include_details_param)
    include_costs_param = _param(params, "incluir_custos")
    include_costs = True if include_costs_param is None else _truthy_param(include_costs_param)

    ano = _parse_int(_param(params, "ano"))
    meses = _parse_mes_list(params.get("mes"))
    if ano is not None:
        routes = _filter_by_period(routes, ano=ano)
    if meses:
        routes = routes[routes["Mes"].isin(meses)].copy()
    data_inicio = pd.to_datetime(_param(params, "data_inicio"), errors="coerce")
    data_fim = pd.to_datetime(_param(params, "data_fim"), errors="coerce")
    route_dates = pd.to_datetime(routes.get("Data"), errors="coerce").dt.normalize()
    if pd.notna(data_inicio):
        routes = routes.loc[route_dates.ge(data_inicio.normalize())].copy()
        route_dates = pd.to_datetime(routes.get("Data"), errors="coerce").dt.normalize()
    if pd.notna(data_fim):
        routes = routes.loc[route_dates.le(data_fim.normalize())].copy()
    routes = _route_filter_values(routes, "PLACA", params.get("placa"))
    routes = _route_filter_values(routes, "Motorista", params.get("motorista"))
    routes = _route_filter_values(routes, "Rota", params.get("rota"))
    routes = _route_filter_values(routes, "Categoria", params.get("categoria"))

    search = str(_param(params, "busca") or "").strip()
    if search:
        target = _normalize_ascii(search).casefold()
        route_text = routes.astype("string").fillna("").apply(
            lambda column: column.map(lambda value: _normalize_ascii(value).casefold())
        )
        route_match = route_text.apply(lambda column: column.str.contains(target, regex=False, na=False)).any(axis=1)
        delivery_text = deliveries.astype("string").fillna("").apply(
            lambda column: column.map(lambda value: _normalize_ascii(value).casefold())
        )
        delivery_match = delivery_text.apply(
            lambda column: column.str.contains(target, regex=False, na=False)
        ).any(axis=1)
        matching_ids = set(deliveries.loc[delivery_match, "Rota ID"].astype("string").tolist())
        route_match |= routes["Rota ID"].astype("string").isin(matching_ids)
        routes = routes.loc[route_match].copy()

    route_ids = set(routes["Rota ID"].dropna().astype("string").tolist())
    filtered_deliveries = deliveries[deliveries["Rota ID"].astype("string").isin(route_ids)].copy()
    route_context_columns = ["Rota ID", "Data", "Rota", "Carga", "PLACA", "Motorista", "Ajudante", "Status"]
    if include_details:
        delivery_details = filtered_deliveries.merge(
            routes[route_context_columns],
            on="Rota ID",
            how="left",
            suffixes=("", " Rota"),
        )
    else:
        delivery_details = pd.DataFrame()

    metric_source = _route_metric_source(routes, filtered_deliveries)
    ranking_motoristas = _route_performance_ranking(metric_source, "Motorista")
    ranking_colaboradores = _route_collaborator_ranking(metric_source)
    collaborator_daily_alerts = _route_collaborator_daily_alerts(metric_source)
    ranking_placas = _route_performance_ranking(metric_source, "PLACA")
    ranking_rotas = _route_performance_ranking(metric_source, "Rota", route_mode=True)

    if filtered_deliveries.empty:
        city_ranking = _empty(["Cidade", "Rotas", "Entregas", "Peso kg", "Valor Notas"])
    else:
        city_source = filtered_deliveries.copy()
        city_source["Peso Pedido"] = pd.to_numeric(city_source["Peso Pedido"], errors="coerce").fillna(0)
        city_source["Valor Nota"] = pd.to_numeric(city_source["Valor Nota"], errors="coerce").fillna(0)
        city_ranking = city_source.groupby("Cidade", dropna=False, as_index=False).agg(
            Rotas=("Rota ID", "nunique"),
            Entregas=("Entrega ID", "nunique"),
            **{"Peso kg": ("Peso Pedido", "sum"), "Valor Notas": ("Valor Nota", "sum")},
        ).sort_values(["Entregas", "Peso kg"], ascending=[False, False])

    if metric_source.empty:
        monthly = pd.DataFrame(
            columns=[
                "Mes", "Rotas", "Entregas", "Peso kg", "KM", "Tempo viagem",
                "Horas trabalhadas", "Duracao media h", "Entregas por hora", "Toneladas por hora",
            ]
        )
    else:
        monthly = metric_source.groupby("Mes", as_index=False).agg(
            Rotas=("Rota ID", "nunique"),
            Entregas=("Entregas", "sum"),
            **{
                "Peso kg": ("Peso Carga", "sum"),
                "KM": ("KM Rodados", "sum"),
                "Tempo viagem": ("Tempo Viagem Horas", "sum"),
                "Horas trabalhadas": ("Horas Trabalhadas", "sum"),
            },
        )
        monthly["Duracao media h"] = monthly["Tempo viagem"].div(monthly["Rotas"].replace(0, pd.NA)).fillna(0.0)
        monthly["Entregas por hora"] = monthly["Entregas"].div(
            monthly["Horas trabalhadas"].replace(0, pd.NA)
        ).fillna(0.0)
        monthly["Toneladas por hora"] = (monthly["Peso kg"] / 1000.0).div(
            monthly["Horas trabalhadas"].replace(0, pd.NA)
        ).fillna(0.0)
        monthly = monthly.sort_values("Mes")

    def nonnegative_cost_param(key: str, default: float) -> float:
        parsed = pd.to_numeric(pd.Series([_param(params, key)]), errors="coerce").iloc[0]
        return max(float(parsed), 0.0) if pd.notna(parsed) else float(default)

    include_dailies_param = _param(params, "incluir_diarias_equipe")
    staff_costs = {
        "include_dailies": True if include_dailies_param is None else _truthy_param(include_dailies_param),
        "include_salaries": _truthy_param(params.get("incluir_salarios_equipe")),
        "driver_local_daily": nonnegative_cost_param("diaria_motorista_local", ROUTE_STAFF_LOCAL_DAILY_RATE),
        "helper_local_daily": nonnegative_cost_param("diaria_ajudante_local", ROUTE_STAFF_LOCAL_DAILY_RATE),
        "driver_other_daily": nonnegative_cost_param("diaria_motorista_outras", ROUTE_STAFF_OTHER_DAILY_RATE),
        "helper_other_daily": nonnegative_cost_param("diaria_ajudante_outras", ROUTE_STAFF_OTHER_DAILY_RATE),
        "driver_hourly_rate": nonnegative_cost_param("salario_hora_motorista", 0.0),
        "helper_hourly_rate": nonnegative_cost_param("salario_hora_ajudante", 0.0),
    }
    # Combustivel, manutencao, pedagio, hoteis e salarios vivem em tabelas
    # distintas. Abas puramente operacionais nao precisam abrir e cruzar todas
    # elas; o payload financeiro continua identico nas telas que o utilizam.
    cost_routes = routes if include_costs else routes.iloc[0:0]
    costs = _route_cost_breakdown(all_routes, cost_routes, filtered_deliveries, staff_costs=staff_costs)
    cost_by_route_id = {
        str(row.get("Rota ID")): row for row in costs.get("rotas", []) if str(row.get("Rota ID") or "").strip()
    }
    alerts: list[dict] = []

    def add_alert(row: pd.Series | dict, level: str, alert_type: str, detail: str) -> None:
        alerts.append(
            {
                "Nivel": level,
                "Tipo": alert_type,
                "Data": row.get("Data"),
                "Rota": row.get("Rota"),
                "PLACA": row.get("PLACA"),
                "Motorista": row.get("Motorista"),
                "Detalhe": detail,
                "Rota ID": row.get("Rota ID"),
            }
        )

    duration_limit = 0.0
    if not metric_source.empty:
        positive_duration = metric_source.loc[metric_source["Tempo Viagem Horas"].gt(0), "Tempo Viagem Horas"]
        if len(positive_duration) >= 4:
            duration_limit = max(float(positive_duration.quantile(0.9)), 24.0)
        for _, row in metric_source.iterrows():
            travel_hours = float(row.get("Tempo Viagem Horas") or 0.0)
            work_hours = float(row.get("Horas Trabalhadas") or 0.0)
            days = max(float(row.get("Dias Rota") or 0.0), 1.0)
            km = float(row.get("KM Rodados") or 0.0)
            if work_hours / days > 12.0:
                add_alert(
                    row,
                    "Alto",
                    "Jornada extensa",
                    f"Media de {work_hours / days:.1f} hora(s) trabalhada(s) por dia.",
                )
            if duration_limit and travel_hours > duration_limit:
                add_alert(
                    row,
                    "Atencao",
                    "Duracao acima do padrao",
                    f"Viagem com {travel_hours:.1f} h; limite estatistico do periodo: {duration_limit:.1f} h.",
                )
            if travel_hours > 0 and work_hours > travel_hours + 0.25:
                add_alert(
                    row,
                    "Alto",
                    "Horario inconsistente",
                    "As horas trabalhadas ficaram maiores que o tempo corrido da viagem.",
                )
            if work_hours > 0 and km / work_hours > 100.0:
                add_alert(
                    row,
                    "Atencao",
                    "KM por hora elevado",
                    f"Relacao de {km / work_hours:.1f} km por hora trabalhada; confira KM e horarios.",
                )
            if float(row.get("_Qualidade") or 0.0) < 99.9:
                add_alert(
                    row,
                    "Informativo",
                    "Dado incompleto",
                    f"Qualidade operacional de {float(row.get('_Qualidade') or 0.0):.0f}%.",
                )

    for route_id, cost_row in cost_by_route_id.items():
        ratio = cost_row.get("Custo sobre ganho %")
        gain = float(cost_row.get("Ganho entregas") or 0.0)
        cost = float(cost_row.get("Custo total") or 0.0)
        if gain <= 0 and cost > 0:
            add_alert(cost_row, "Alto", "Custo sem ganho", "A rota possui custo calculado, mas nao possui valor de notas.")
        elif ratio is not None and float(ratio) >= 100:
            add_alert(cost_row, "Alto", "Custo acima do ganho", f"O custo representa {float(ratio):.1f}% do ganho.")
        elif ratio is not None and float(ratio) >= 80:
            add_alert(cost_row, "Atencao", "Custo elevado", f"O custo representa {float(ratio):.1f}% do ganho.")

    level_order = {"Alto": 0, "Atencao": 1, "Informativo": 2}
    alerts.sort(key=lambda row: (level_order.get(str(row.get("Nivel")), 9), str(row.get("Data") or "")), reverse=False)

    time_columns = [
        "Rota ID", "Data", "Rota", "Carga", "PLACA", "Motorista", "Ajudante", "Categoria", "Saida", "Retorno",
        "Tempo Viagem Horas", "Horas Trabalhadas", "Dias Rota", "KM Rodados", "Entregas", "Peso Carga",
        "_Entrega Hora", "_Ton Hora", "_Qualidade", "Jornadas",
    ]
    time_columns = [column for column in time_columns if column in metric_source.columns]
    time_details = metric_source[time_columns].copy() if time_columns else pd.DataFrame()
    if not time_details.empty:
        time_details = time_details.rename(
            columns={
                "_Entrega Hora": "Entregas por hora",
                "_Ton Hora": "Toneladas por hora",
                "_Qualidade": "Qualidade dos dados %",
            }
        ).sort_values(["Data", "Rota"], ascending=[False, True])

    def best_record(ranking_df: pd.DataFrame, label: str) -> dict:
        if ranking_df.empty:
            return {}
        candidates = ranking_df
        if label == "Motorista" and int(ranking_df["Rotas"].max()) >= 3:
            candidates = ranking_df[ranking_df["Rotas"] >= 3]
        row = candidates.iloc[0].to_dict()
        return {key: _route_record_value(value) for key, value in row.items()}

    total_routes = int(metric_source["Rota ID"].nunique()) if not metric_source.empty else 0
    total_deliveries = int(filtered_deliveries["Entrega ID"].nunique()) if not filtered_deliveries.empty else 0
    total_weight = float(metric_source["Peso Carga"].sum()) if not metric_source.empty else 0.0
    total_km = float(metric_source["KM Rodados"].sum()) if not metric_source.empty else 0.0
    travel_total = float(metric_source["Tempo Viagem Horas"].sum()) if not metric_source.empty else 0.0
    work_total = float(metric_source["Horas Trabalhadas"].sum()) if not metric_source.empty else 0.0
    days_total = float(metric_source["Dias Rota"].sum()) if not metric_source.empty else 0.0

    return {
        **options,
        "total_rotas": total_routes,
        "rotas_concluidas": total_routes,
        "entregas_total": total_deliveries,
        "peso_total": total_weight,
        "km_total": total_km,
        "horas_total": travel_total,
        "horas_trabalhadas_total": work_total,
        "tempo_medio_rota": travel_total / total_routes if total_routes else 0.0,
        "horas_medias_rota": work_total / total_routes if total_routes else 0.0,
        "dias_medios_rota": days_total / total_routes if total_routes else 0.0,
        "entregas_por_rota": total_deliveries / total_routes if total_routes else 0.0,
        "peso_medio_rota": total_weight / total_routes if total_routes else 0.0,
        "km_medio_rota": total_km / total_routes if total_routes else 0.0,
        "entregas_por_hora": total_deliveries / work_total if work_total else 0.0,
        "toneladas_por_hora": (total_weight / 1000.0) / work_total if work_total else 0.0,
        "qualidade_media": float(metric_source["_Qualidade"].mean()) if not metric_source.empty else 0.0,
        "melhor_motorista": best_record(ranking_motoristas, "Motorista"),
        "melhor_rota": best_record(ranking_rotas, "Rota"),
        "melhor_placa": best_record(ranking_placas, "PLACA"),
        "evolucao_mensal": _route_records(monthly),
        "tempos_rotas": _route_records(time_details),
        "custos": costs,
        "configuracao_custos_equipe": staff_costs,
        "alertas": alerts,
        "rotas_detalhes": (
            _route_records(routes.sort_values(["Data", "Rota"], ascending=[False, True]))
            if include_details
            else []
        ),
        "entregas_detalhes": _route_records(delivery_details),
        "ranking_motoristas": _route_records(ranking_motoristas),
        "ranking_colaboradores": _route_records(ranking_colaboradores),
        "alertas_jornada_colaboradores": _route_records(collaborator_daily_alerts),
        "ranking_placas": _route_records(ranking_placas),
        "ranking_rotas": _route_records(ranking_rotas),
        "ranking_cidades": _route_records(city_ranking),
    }


def data_vex(params: dict | None = None) -> dict:
    params = params or {}
    ano = _parse_int(_param(params, "ano"))
    meses = _parse_mes_list(params.get("mes"))
    placa = _param(params, "placa")

    df_comb = _only_registered_category(load_combustivel(), "Vex")
    df_manu = _only_registered_category(load_manutencao(), "Vex")
    df_hoteis = load_hoteis().iloc[0:0].copy()
    df_ped = _only_registered_category(load_pedagio(), "Vex")
    df_aluguel = _expand_aluguel_periods(load_aluguel_veiculos())
    km_rodados = _only_registered_category(_apply_plate_categories(load_combustivel_km()), "Vex")

    anos_disponiveis: set[int] = set()
    for df_src in (df_comb, df_manu, df_hoteis, df_ped, df_aluguel, km_rodados):
        anos_disponiveis.update(_unique_years(df_src))
        anos_disponiveis.update(df_src.attrs.get("anos_sheets", []))

    def _meses_disponiveis(*dfs: pd.DataFrame) -> list[str]:
        frames = [df for df in dfs if not df.empty and "Mes" in df.columns]
        if not frames:
            return []
        merged = pd.concat(frames, ignore_index=True)
        return _unique_sorted(merged, "Mes")

    df_meses_base = [df_comb, df_manu, df_hoteis, df_ped, df_aluguel, km_rodados]
    if ano is not None:
        df_meses_base = [_filter_by_period(df, ano=ano) for df in df_meses_base]
    meses_disponiveis = _meses_disponiveis(*df_meses_base)

    df_placas_base = [df_comb, df_manu, df_ped, df_aluguel, km_rodados]
    if ano is not None:
        df_placas_base = [_filter_by_period(df, ano=ano) for df in df_placas_base]
    if meses:
        df_placas_base = [df[df["Mes"].isin(meses)] for df in df_placas_base]
    frames = [df[["PLACA"]] for df in df_placas_base if "PLACA" in df.columns]
    placas_disponiveis = _unique_sorted(pd.concat(frames, ignore_index=True), "PLACA") if frames else []

    def _apply_filters(df: pd.DataFrame) -> pd.DataFrame:
        if ano is not None:
            df = _filter_by_period(df, ano=ano)
        if meses:
            df = df[df["Mes"].isin(meses)]
        if placa and placa != "Todos" and "PLACA" in df.columns:
            df = df[df["PLACA"] == _normalize_plate_value(placa)]
        return df

    df_comb = _apply_filters(df_comb)
    df_manu = _apply_filters(df_manu)
    df_hoteis = _apply_filters(df_hoteis)
    df_ped = _apply_filters(df_ped)
    df_aluguel = _apply_filters(df_aluguel)

    km_override = None
    if isinstance(km_rodados, pd.DataFrame) and not km_rodados.empty:
        km_override = km_rodados.copy()
        if ano is not None:
            km_override = km_override[pd.to_datetime(km_override["Mes"], errors="coerce").dt.year == ano]
        if meses:
            km_override = km_override[km_override["Mes"].isin(meses)]
        if placa and placa != "Todos":
            km_override = km_override[km_override["PLACA"] == _normalize_plate_value(placa)]
        if km_override.empty:
            km_override = None

    total_comb = float(pd.to_numeric(df_comb.get("Custo"), errors="coerce").sum()) if "Custo" in df_comb else 0.0
    if km_override is not None and "Km Rodados" in km_override.columns:
        km_total = float(pd.to_numeric(km_override["Km Rodados"], errors="coerce").sum())
    else:
        km_total = 0.0
    litros_total = float(pd.to_numeric(df_comb.get("Litros"), errors="coerce").sum()) if "Litros" in df_comb else 0.0
    total_manu = float(pd.to_numeric(df_manu.get("Custo"), errors="coerce").sum()) if "Custo" in df_manu else 0.0
    total_hoteis = 0.0
    total_ped = float(pd.to_numeric(df_ped.get("Custo"), errors="coerce").sum()) if "Custo" in df_ped else 0.0
    total_aluguel = float(pd.to_numeric(df_aluguel.get("Custo"), errors="coerce").sum()) if "Custo" in df_aluguel else 0.0
    total_vex = total_comb + total_manu + total_hoteis + total_ped + total_aluguel

    monthly_map: dict[str, float] = {}
    for src, key in (
        (_group_sum(df_comb, "Mes", "Custo", sort_by="group"), "Custo"),
        (_group_sum(df_manu, "Mes", "Custo", sort_by="group"), "Custo"),
        (_group_sum(df_ped, "Mes", "Custo", sort_by="group"), "Custo"),
        (_group_sum(df_aluguel, "Mes", "Custo", sort_by="group"), "Custo"),
    ):
        for mes_val, valor in zip(src.get("Mes", []), src.get(key, [])):
            monthly_map[mes_val] = monthly_map.get(mes_val, 0.0) + float(valor or 0)

    placa_totais: dict[str, float] = {}
    for df_src, col_valor in ((df_comb, "Custo"), (df_manu, "Custo"), (df_ped, "Custo"), (df_aluguel, "Custo")):
        if df_src.empty or "PLACA" not in df_src.columns or col_valor not in df_src.columns:
            continue
        df_val = df_src.dropna(subset=["PLACA"]).copy()
        df_val[col_valor] = pd.to_numeric(df_val[col_valor], errors="coerce")
        for placa_val, total in df_val.groupby("PLACA")[col_valor].sum().items():
            key = str(placa_val).strip()
            placa_totais[key] = placa_totais.get(key, 0.0) + float(total or 0.0)

    placas_ordenadas = sorted(placa_totais.items(), key=lambda item: item[1], reverse=True)
    meses_sorted = sorted(monthly_map.keys())
    km_mensal = _ranking_monthly_km(km_override if km_override is not None else _empty(_COMBUSTIVEL_KM_COLUMNS), df_comb)
    litros_mensal = _group_sum(df_comb, "Mes", "Litros", sort_by="group")
    return {
        "anos": sorted(anos_disponiveis),
        "meses": meses_disponiveis,
        "placas": placas_disponiveis,
        "total_vex": round(total_vex, 2),
        "combustivel_total": round(total_comb, 2),
        "manutencao_total": round(total_manu, 2),
        "hoteis_total": round(total_hoteis, 2),
        "pedagio_total": round(total_ped, 2),
        "aluguel_veiculos_total": round(total_aluguel, 2),
        "km_total": round(km_total, 2),
        "litros_total": round(litros_total, 2),
        "km_por_litro": round((km_total / litros_total) if litros_total else 0.0, 3),
        "custo_por_km": round((total_vex / km_total) if km_total else 0.0, 4),
        "custo_por_litro": round((total_comb / litros_total) if litros_total else 0.0, 4),
        "mensal_total": {"Mes": meses_sorted, "Valor": [round(monthly_map[mes], 2) for mes in meses_sorted]},
        "km_mensal": km_mensal,
        "litros_mensal": litros_mensal,
        "aluguel_mensal": _group_sum(df_aluguel, "Mes", "Custo", sort_by="group"),
        "por_area": {
            "Area": ["Combustível", "Manutenção", "Pedágio", "Aluguel de veículos"],
            "Valor": [round(total_comb, 2), round(total_manu, 2), round(total_ped, 2), round(total_aluguel, 2)],
        },
        "gasto_por_placa": {"PLACA": [item[0] for item in placas_ordenadas], "Valor": [round(item[1], 2) for item in placas_ordenadas]},
    }


def _ranking_parse_category_list(raw) -> list[str]:
    categorias: list[str] = []
    for value in _as_list(raw):
        if value in (None, "", "Todos"):
            continue
        for part in str(value).split(","):
            categoria = part.strip()
            if not categoria or categoria.lower() == "todos":
                continue
            normalized = _normalize_category_value(categoria)
            if normalized not in categorias:
                categorias.append(normalized)
    return categorias


def _ranking_filter_categories(df: pd.DataFrame, categorias: list[str]) -> pd.DataFrame:
    if not categorias:
        return df
    if df.empty or "Categoria" not in df.columns:
        return df.iloc[0:0].copy()
    targets = {categoria.lower() for categoria in categorias}
    mask = _normalize_categoria(df["Categoria"]).isin(targets)
    return df.loc[mask].copy()


def _truthy_param(value) -> bool:
    raw = _param({"value": value}, "value")
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in {"1", "true", "sim", "yes", "on"}


def _ranking_valid_plate(value) -> bool:
    if pd.isna(value):
        return False
    text = str(value).strip().upper()
    return text != "SEM PLACA" and _is_plate_identifier(text)


def _ranking_filter_valid_plates(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty or "PLACA" not in df.columns:
        return df.iloc[0:0].copy()
    return df[df["PLACA"].apply(_ranking_valid_plate)].copy()


def _ranking_parse_plate_list(raw) -> list[str]:
    plates: list[str] = []
    for value in _as_list(raw):
        if value in (None, "", "Todos"):
            continue
        for part in str(value).split(","):
            plate = _normalize_plate_value(part.strip())
            if _ranking_valid_plate(plate):
                plates.append(str(plate))
    return sorted(set(plates))


def _ranking_filter_plates(df: pd.DataFrame, placas: list[str]) -> pd.DataFrame:
    if not placas:
        return df
    if df.empty or "PLACA" not in df.columns:
        return df.iloc[0:0].copy()
    return df[df["PLACA"].isin(placas)].copy()


def _ranking_parse_route_list(raw) -> list[str]:
    routes: list[str] = []
    seen: set[str] = set()
    for value in _as_list(raw):
        if value in (None, "", "Todos"):
            continue
        for part in str(value).split(","):
            route = part.strip()
            key = route.casefold()
            if not route or key == "todos" or key in seen:
                continue
            seen.add(key)
            routes.append(route)
    return routes


_RANKING_NO_ROUTE_LABEL = "Sem rota"


def _ranking_route_labels(df: pd.DataFrame) -> pd.Series:
    if df.empty or "Rota" not in df.columns:
        return pd.Series(_RANKING_NO_ROUTE_LABEL, index=df.index, dtype="string")
    routes = df["Rota"].astype("string").fillna("").str.strip()
    return routes.mask(routes.eq(""), _RANKING_NO_ROUTE_LABEL)


def _ranking_filter_routes(df: pd.DataFrame, routes: list[str]) -> pd.DataFrame:
    if not routes:
        return df
    if df.empty or "Rota" not in df.columns:
        return df.iloc[0:0].copy()
    targets = {route.casefold() for route in routes}
    normalized = _ranking_route_labels(df).str.casefold()
    return df.loc[normalized.isin(targets)].copy()


def _ranking_eligible_route_weight_rows(
    df_peso: pd.DataFrame,
    df_route_km: pd.DataFrame,
) -> pd.DataFrame:
    """Mantém Freteiros e placas com rodagem cadastrada na rota e no mês."""
    required = {"Mes", "Rota", "PLACA", "Categoria"}
    if df_peso.empty or not required.issubset(df_peso.columns):
        return df_peso.iloc[0:0].copy()

    work = df_peso.copy()
    work["__Route"] = work["Rota"].astype("string").fillna("").str.strip().str.casefold()
    work["__Month"] = work["Mes"].astype("string").fillna("").str.strip()
    work["__Plate"] = work["PLACA"].astype("string").fillna("").str.strip()
    is_freighter = _normalize_categoria(work["Categoria"]).eq("freteiro")

    registered_keys: set[tuple[str, str, str]] = set()
    route_required = {"Mes", "Rota", "PLACA", "Km Rodados"}
    if not df_route_km.empty and route_required.issubset(df_route_km.columns):
        registered = df_route_km[["Mes", "Rota", "PLACA", "Km Rodados"]].copy()
        registered["Km Rodados"] = pd.to_numeric(
            registered["Km Rodados"], errors="coerce"
        ).fillna(0.0)
        registered = registered[registered["Km Rodados"] > 0]
        registered_keys = {
            (str(month).strip(), str(route).strip().casefold(), str(plate).strip())
            for month, route, plate in registered[["Mes", "Rota", "PLACA"]].itertuples(index=False)
            if str(month).strip() and str(route).strip() and str(plate).strip()
        }

    row_keys = pd.Series(
        list(zip(work["__Month"], work["__Route"], work["__Plate"])),
        index=work.index,
        dtype="object",
    )
    has_registered_mileage = row_keys.isin(registered_keys)
    has_route = work["__Route"].ne("")
    return work.loc[has_route & (is_freighter | has_registered_mileage)].drop(
        columns=["__Route", "__Month", "__Plate"]
    )


def _ranking_filter_route_day_rows(df: pd.DataFrame, route_weight_rows: pd.DataFrame) -> pd.DataFrame:
    """Mantém lançamentos ocorridos na mesma data e placa dos pesos da rota."""
    required = {"Data", "PLACA"}
    if df.empty or route_weight_rows.empty:
        return df.iloc[0:0].copy()
    if not required.issubset(df.columns) or not required.issubset(route_weight_rows.columns):
        return df.iloc[0:0].copy()

    route_days = route_weight_rows[["Data", "PLACA"]].copy()
    route_days["__RouteDate"] = pd.to_datetime(route_days["Data"], errors="coerce").dt.normalize()
    route_days["__RoutePlate"] = route_days["PLACA"].astype("string").str.strip()
    route_days = (
        route_days.dropna(subset=["__RouteDate", "__RoutePlate"])
        .loc[lambda frame: frame["__RoutePlate"] != "", ["__RouteDate", "__RoutePlate"]]
        .drop_duplicates()
    )
    if route_days.empty:
        return df.iloc[0:0].copy()

    work = df.copy()
    work["__RouteDate"] = pd.to_datetime(work["Data"], errors="coerce").dt.normalize()
    work["__RoutePlate"] = work["PLACA"].astype("string").str.strip()
    matched = work.merge(route_days, on=["__RouteDate", "__RoutePlate"], how="inner", sort=False)
    return matched.drop(columns=["__RouteDate", "__RoutePlate"])


def _ranking_imported_route_frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Converte as rotas dos PDFs em fontes compatíveis com o ranking."""
    weight_columns = [*_PESO_COLUMNS, "Rota ID", "_RouteSourceId", "_DeliveryCount"]
    km_columns = [*_RODAGEM_ROTA_COLUMNS, "Data", "Rota ID", "Categoria"]
    context_columns = [
        "Rota ID",
        "Rota",
        "PLACA",
        "Categoria",
        "Data",
        "Mes",
        "Saida",
        "Retorno",
        "KM Rodados",
        "Cidades",
    ]
    try:
        routes = load_rotas()
        deliveries = load_rota_entregas()
    except Exception:
        return (
            pd.DataFrame(columns=weight_columns),
            pd.DataFrame(columns=km_columns),
            pd.DataFrame(columns=context_columns),
        )
    if routes.empty:
        return (
            pd.DataFrame(columns=weight_columns),
            pd.DataFrame(columns=km_columns),
            pd.DataFrame(columns=context_columns),
        )

    # Mantem a mesma regra dos graficos de Rotas: registros apenas marcados
    # como concluidos, mas ainda incompletos, nao entram nos indicadores.
    work = _completed_route_rows(routes)
    for column in ("Saida", "Retorno", "Data", "Previsao"):
        work[column] = pd.to_datetime(work.get(column), errors="coerce")
    route_date = work["Saida"].combine_first(work["Data"]).combine_first(work["Previsao"])
    work["Data"] = route_date.dt.normalize()
    work["Mes"] = work["Data"].dt.to_period("M").astype("string")
    work["Rota"] = work["Rota"].astype("string").fillna("").str.strip()
    work["PLACA"] = _normalize_plate_series(work["PLACA"])
    work["Categoria"] = work["Categoria"].apply(_normalize_category_value)
    work["KM Rodados"] = pd.to_numeric(work["KM Rodados"], errors="coerce").fillna(0.0).clip(lower=0)
    work = work.loc[
        work["Data"].notna()
        & work["Rota"].ne("")
        & work["PLACA"].apply(_ranking_valid_plate)
    ].copy()
    if work.empty:
        return (
            pd.DataFrame(columns=weight_columns),
            pd.DataFrame(columns=km_columns),
            pd.DataFrame(columns=context_columns),
        )

    city_map: dict[str, list[str]] = {}
    if not deliveries.empty and {"Rota ID", "Cidade"}.issubset(deliveries.columns):
        delivery_cities = deliveries[["Rota ID", "Cidade"]].copy()
        delivery_cities["Rota ID"] = delivery_cities["Rota ID"].astype("string").fillna("").str.strip()
        delivery_cities["Cidade"] = delivery_cities["Cidade"].astype("string").fillna("").str.strip()
        city_map = {
            str(route_id): sorted(
                {city for city in values if city},
                key=str.casefold,
            )
            for route_id, values in delivery_cities.groupby("Rota ID")["Cidade"]
        }
    work["Cidades"] = work["Rota ID"].map(lambda value: city_map.get(str(value), []))
    context = work[context_columns].copy()

    km_rows = work[["Mes", "Rota", "PLACA", "KM Rodados", "Data", "Rota ID", "Categoria"]].rename(
        columns={"KM Rodados": "Km Rodados"}
    )

    weight_rows = pd.DataFrame(columns=weight_columns)
    if not deliveries.empty and "Rota ID" in deliveries.columns:
        delivery_columns = ["Entrega ID", "Rota ID", "Cidade", "Peso Pedido", "Valor Nota"]
        delivery_rows = deliveries.copy()
        for column in delivery_columns:
            if column not in delivery_rows.columns:
                delivery_rows[column] = pd.NA
        # O Neon pode conter colunas extras de importações anteriores (como
        # Mes, Data ou PLACA). Se elas entrarem no merge, o pandas cria
        # sufixos _x/_y e a coluna oficial da rota deixa de ser encontrada.
        delivery_rows = delivery_rows[delivery_columns].copy()
        delivery_rows["Rota ID"] = delivery_rows["Rota ID"].astype("string").fillna("").str.strip()
        route_details = work[["Rota ID", "Data", "Mes", "Rota", "PLACA", "Categoria"]].copy()
        delivery_rows = delivery_rows.merge(route_details, on="Rota ID", how="inner")
        if not delivery_rows.empty:
            weight_rows = pd.DataFrame(
                {
                    "Data": delivery_rows["Data"],
                    "Mes": delivery_rows["Mes"],
                    "Cidade": delivery_rows.get("Cidade", ""),
                    "Rota": delivery_rows["Rota"],
                    "Peso": pd.to_numeric(delivery_rows.get("Peso Pedido"), errors="coerce").fillna(0.0),
                    "Valor": pd.to_numeric(delivery_rows.get("Valor Nota"), errors="coerce").fillna(0.0),
                    "PLACA": delivery_rows["PLACA"],
                    "Categoria": delivery_rows["Categoria"],
                    "Rota ID": delivery_rows["Rota ID"],
                    "_RouteSourceId": delivery_rows.get("Entrega ID", delivery_rows.index).astype("string"),
                    "_DeliveryCount": 1,
                }
            )

    represented_ids = set(weight_rows.get("Rota ID", pd.Series(dtype="string")).astype("string"))
    missing_routes = work.loc[~work["Rota ID"].astype("string").isin(represented_ids)].copy()
    if not missing_routes.empty:
        placeholders = pd.DataFrame(
            {
                "Data": missing_routes["Data"],
                "Mes": missing_routes["Mes"],
                "Cidade": "",
                "Rota": missing_routes["Rota"],
                "Peso": pd.to_numeric(missing_routes["Peso Carga"], errors="coerce").fillna(0.0),
                "Valor": 0.0,
                "PLACA": missing_routes["PLACA"],
                "Categoria": missing_routes["Categoria"],
                "Rota ID": missing_routes["Rota ID"],
                "_RouteSourceId": missing_routes["Rota ID"].astype("string"),
                "_DeliveryCount": 0,
            }
        )
        weight_rows = pd.concat([weight_rows, placeholders], ignore_index=True)

    # Uma linha sem peso para cada dia adicional mantém manutenção, pedágio,
    # salário e hotel alinhados aos dias reais da viagem sem duplicar entregas.
    additional_days: list[dict] = []
    for _, route in work.iterrows():
        start = pd.to_datetime(route.get("Saida"), errors="coerce")
        end = pd.to_datetime(route.get("Retorno"), errors="coerce")
        if pd.isna(start):
            start = pd.to_datetime(route.get("Data"), errors="coerce")
        if pd.isna(end):
            end = start
        if pd.isna(start) or pd.isna(end):
            continue
        for day in pd.date_range(start.normalize(), end.normalize(), freq="D")[1:]:
            route_id = str(route.get("Rota ID") or "")
            additional_days.append(
                {
                    "Data": day,
                    "Mes": day.to_period("M").strftime("%Y-%m"),
                    "Cidade": "",
                    "Rota": route.get("Rota"),
                    "Peso": 0.0,
                    "Valor": 0.0,
                    "PLACA": route.get("PLACA"),
                    "Categoria": route.get("Categoria"),
                    "Rota ID": route_id,
                    "_RouteSourceId": f"route-day:{route_id}:{day.date().isoformat()}",
                    "_DeliveryCount": 0,
                }
            )
    if additional_days:
        weight_rows = pd.concat([weight_rows, pd.DataFrame(additional_days)], ignore_index=True)

    return (
        weight_rows[weight_columns].reset_index(drop=True),
        km_rows[km_columns].reset_index(drop=True),
        context[context_columns].reset_index(drop=True),
    )


def _ranking_location_score(station: object, cities: object) -> float:
    if station is None or pd.isna(station):
        return 0.0
    station_text = re.sub(r"[^a-z0-9 ]+", " ", str(_normalize_ascii(station)).casefold())
    station_text = re.sub(r"\s+", " ", station_text).strip()
    if not station_text or not isinstance(cities, (list, tuple, set)):
        return 0.0
    ignored = {"posto", "postos", "auto", "rede", "combustivel", "combustiveis", "ltda", "br"}
    station_tokens = {token for token in station_text.split() if len(token) > 2 and token not in ignored}
    best = 0.0
    for city in cities:
        if city is None or pd.isna(city):
            continue
        city_text = re.sub(r"[^a-z0-9 ]+", " ", str(_normalize_ascii(city)).casefold())
        city_text = re.sub(r"\s+", " ", city_text).strip()
        if not city_text:
            continue
        city_tokens = {token for token in city_text.split() if len(token) > 2}
        overlap = len(station_tokens & city_tokens) / max(len(city_tokens), 1)
        similarity = SequenceMatcher(None, station_text, city_text).ratio()
        exact_bonus = 1.0 if city_text in station_text else 0.0
        best = max(best, exact_bonus * 2.0 + overlap + similarity * 0.25)
    return best


def _ranking_allocate_fuel_to_imported_routes(
    df_comb: pd.DataFrame,
    route_context: pd.DataFrame,
) -> tuple[pd.DataFrame, list[str]]:
    """Associa abastecimentos por placa, janela da viagem e proximidade textual."""
    output_columns = [*df_comb.columns.tolist(), "Rota", "Rota ID", "Criterio Rota"]
    output_columns = list(dict.fromkeys(output_columns))
    if df_comb.empty or route_context.empty or not {"Data", "PLACA"}.issubset(df_comb.columns):
        return pd.DataFrame(columns=output_columns), []

    context = route_context.copy()
    context["Saida"] = pd.to_datetime(context["Saida"], errors="coerce")
    context["Retorno"] = pd.to_datetime(context["Retorno"], errors="coerce")
    context["Data"] = pd.to_datetime(context["Data"], errors="coerce").dt.normalize()
    context["__Start"] = context["Saida"].combine_first(context["Data"])
    context["__End"] = context["Retorno"].combine_first(context["__Start"])
    context["__StartDay"] = context["__Start"].dt.normalize()
    context["__EndDay"] = context["__End"].dt.normalize()
    context["PLACA"] = context["PLACA"].astype("string").fillna("").str.strip()
    context = context.dropna(subset=["__StartDay", "__EndDay"])
    if context.empty:
        return pd.DataFrame(columns=output_columns), []

    allocated: list[dict] = []
    unmatched = 0
    ambiguous = 0
    no_location = 0
    for fuel_index, fuel_row in df_comb.iterrows():
        fuel_date = pd.to_datetime(fuel_row.get("Data"), errors="coerce")
        plate = str(fuel_row.get("PLACA") or "").strip()
        if pd.isna(fuel_date) or not plate:
            unmatched += 1
            continue
        fuel_day = fuel_date.normalize()
        candidates = context.loc[context["PLACA"].eq(plate)].copy()
        if candidates.empty:
            unmatched += 1
            continue
        candidates["__DayDistance"] = candidates.apply(
            lambda row: (
                0
                if row["__StartDay"] <= fuel_day <= row["__EndDay"]
                else min(abs((fuel_day - row["__StartDay"]).days), abs((fuel_day - row["__EndDay"]).days))
            ),
            axis=1,
        )
        candidates = candidates.loc[candidates["__DayDistance"] <= 1].copy()
        if candidates.empty:
            unmatched += 1
            continue
        station = fuel_row.get("POSTOS", "")
        candidates["__LocationScore"] = candidates["Cidades"].map(
            lambda cities: _ranking_location_score(station, cities)
        )
        candidates["__TimeDistance"] = candidates["__Start"].map(
            lambda value: abs((fuel_date - value).total_seconds()) if pd.notna(value) else float("inf")
        )
        min_day = candidates["__DayDistance"].min()
        candidates = candidates.loc[candidates["__DayDistance"].eq(min_day)]
        max_location = candidates["__LocationScore"].max()
        if max_location >= 0.5:
            candidates = candidates.loc[candidates["__LocationScore"].eq(max_location)]
            criterion = "placa, período e proximidade do posto"
        else:
            no_location += 1
            min_time = candidates["__TimeDistance"].min()
            candidates = candidates.loc[candidates["__TimeDistance"].eq(min_time)]
            criterion = "placa e período; posto sem cidade identificável"

        route_names = candidates["Rota"].astype("string").fillna("").str.strip()
        unique_route_names = route_names[route_names.ne("")].drop_duplicates().tolist()
        if len(unique_route_names) > 1:
            ambiguous += 1
            criterion += "; valor dividido entre rotas empatadas"
        divisor = max(len(candidates), 1)
        for _, candidate in candidates.iterrows():
            output = fuel_row.to_dict()
            for value_column in ("Custo", "Litros"):
                value = pd.to_numeric(pd.Series([output.get(value_column)]), errors="coerce").iloc[0]
                output[value_column] = float(value) / divisor if pd.notna(value) else 0.0
            output["Rota"] = candidate["Rota"]
            output["Rota ID"] = candidate["Rota ID"]
            output["Criterio Rota"] = criterion
            output["_FuelSourceId"] = f"fuel:{fuel_index}"
            output["_RouteSourceId"] = f"fuel:{fuel_index}:{candidate['Rota ID']}"
            allocated.append(output)

    warnings: list[str] = []
    if unmatched:
        warnings.append(
            f"{unmatched} abastecimento(s) não foram ligados a uma rota: não havia viagem da mesma placa até 1 dia antes/depois."
        )
    if no_location:
        warnings.append(
            f"Em {no_location} abastecimento(s), o posto não indicava uma cidade reconhecível; foi usada a rota mais próxima no tempo."
        )
    if ambiguous:
        warnings.append(
            f"{ambiguous} abastecimento(s) ficaram empatados entre rotas e tiveram custo e litros divididos para não duplicar valores."
        )
    result = pd.DataFrame(allocated)
    if result.empty:
        return pd.DataFrame(columns=output_columns), warnings
    for column in output_columns:
        if column not in result.columns:
            result[column] = pd.NA
    return result, warnings


def _ranking_route_fuel_costs(
    df_route_km: pd.DataFrame,
    df_comb: pd.DataFrame,
    df_km: pd.DataFrame,
) -> tuple[pd.DataFrame, list[str]]:
    """Estima combustível da rota pelo custo/km mensal geral de cada placa."""
    columns = [
        "Mes",
        "Rota",
        "PLACA",
        "Km Rota",
        "Combustivel Mes",
        "Km Geral Mes",
        "Custo por Km",
        "Custo",
    ]
    required = {"Mes", "Rota", "PLACA", "Km Rodados"}
    if df_route_km.empty or not required.issubset(df_route_km.columns):
        return pd.DataFrame(columns=columns), []

    route_km = df_route_km[["Mes", "Rota", "PLACA", "Km Rodados"]].copy()
    route_km["Mes"] = route_km["Mes"].astype("string").str.strip()
    route_km["Rota"] = route_km["Rota"].astype("string").fillna("").str.strip().str.upper()
    route_km["PLACA"] = route_km["PLACA"].astype("string").fillna("").str.strip()
    route_km["Km Rodados"] = pd.to_numeric(route_km["Km Rodados"], errors="coerce").fillna(0.0).clip(lower=0)
    route_km = route_km[
        (route_km["Mes"] != "")
        & (route_km["Rota"] != "")
        & (route_km["PLACA"] != "")
        & (route_km["Km Rodados"] > 0)
    ]
    route_km = route_km.groupby(["Mes", "Rota", "PLACA"], as_index=False)["Km Rodados"].sum()
    if route_km.empty:
        return pd.DataFrame(columns=columns), []

    def _monthly_plate_sum(df: pd.DataFrame, value_column: str, output_column: str) -> pd.DataFrame:
        if df.empty or not {"Mes", "PLACA", value_column}.issubset(df.columns):
            return pd.DataFrame(columns=["Mes", "PLACA", output_column])
        work = df[["Mes", "PLACA", value_column]].copy()
        work["Mes"] = work["Mes"].astype("string").str.strip()
        work["PLACA"] = work["PLACA"].astype("string").fillna("").str.strip()
        work[value_column] = pd.to_numeric(work[value_column], errors="coerce").fillna(0.0).clip(lower=0)
        work = work[(work["Mes"] != "") & (work["PLACA"] != "")]
        return (
            work.groupby(["Mes", "PLACA"], as_index=False)[value_column]
            .sum()
            .rename(columns={value_column: output_column})
        )

    fuel = _monthly_plate_sum(df_comb, "Custo", "Combustivel Mes")
    general_km = _monthly_plate_sum(df_km, "Km Rodados", "Km Geral Mes")
    result = route_km.rename(columns={"Km Rodados": "Km Rota"})
    result = result.merge(fuel, on=["Mes", "PLACA"], how="left")
    result = result.merge(general_km, on=["Mes", "PLACA"], how="left")
    result["Combustivel Mes"] = result["Combustivel Mes"].fillna(0.0)
    result["Km Geral Mes"] = result["Km Geral Mes"].fillna(0.0)
    valid_km = result["Km Geral Mes"] > 0
    result["Custo por Km"] = 0.0
    result.loc[valid_km, "Custo por Km"] = (
        result.loc[valid_km, "Combustivel Mes"] / result.loc[valid_km, "Km Geral Mes"]
    )
    result["Custo"] = result["Custo por Km"] * result["Km Rota"]

    warnings: list[str] = []
    for row in result.loc[~valid_km].itertuples(index=False):
        warnings.append(
            f"{row.Mes} - {row.PLACA} - {row.Rota}: sem KM mensal geral para calcular o combustível."
        )
    missing_fuel = valid_km & (result["Combustivel Mes"] <= 0)
    for row in result.loc[missing_fuel].itertuples(index=False):
        warnings.append(
            f"{row.Mes} - {row.PLACA} - {row.Rota}: sem custo de combustível no mês."
        )

    allocated = result.groupby(["Mes", "PLACA"], as_index=False)["Km Rota"].sum()
    allocated = allocated.merge(general_km, on=["Mes", "PLACA"], how="left")
    allocated["Km Geral Mes"] = allocated["Km Geral Mes"].fillna(0.0)
    for _, row in allocated.loc[
        (allocated["Km Geral Mes"] > 0) & (allocated["Km Rota"] > allocated["Km Geral Mes"] + 0.001)
    ].iterrows():
        warnings.append(
            f"{row['Mes']} - {row['PLACA']}: KM das rotas ({row['Km Rota']:.0f}) "
            f"maior que o KM geral do mês ({row['Km Geral Mes']:.0f})."
        )

    return result[columns].sort_values(["Mes", "Rota", "PLACA"]).reset_index(drop=True), warnings


def _ranking_sum_by_plate(df: pd.DataFrame, value_col: str) -> dict[str, float]:
    if df.empty or "PLACA" not in df.columns or value_col not in df.columns:
        return {}
    data = df.dropna(subset=["PLACA"]).copy()
    data[value_col] = pd.to_numeric(data[value_col], errors="coerce").fillna(0)
    grouped = data.groupby("PLACA")[value_col].sum()
    return {str(placa): float(valor or 0) for placa, valor in grouped.items()}


def _ranking_type_total(df: pd.DataFrame, tipo: str) -> float:
    if df.empty or "Tipo" not in df.columns or "Custo" not in df.columns:
        return 0.0
    normalized_type = _normalize_tipo_value(tipo)
    type_values = df["Tipo"].apply(_normalize_tipo_value)
    costs = pd.to_numeric(df["Custo"], errors="coerce").fillna(0.0)
    return float(costs.loc[type_values == normalized_type].sum())


def _ranking_stationary_fleet_cost(df_pedagio: pd.DataFrame) -> float:
    fixed_vehicle_types = ("Seguro", "IPVA", "Rastreador", "Licenciamento", "DPVAT")
    return sum(_ranking_type_total(df_pedagio, tipo) for tipo in fixed_vehicle_types)


def _ranking_count_by_plate(df: pd.DataFrame) -> dict[str, int]:
    if df.empty or "PLACA" not in df.columns:
        return {}
    data = df.dropna(subset=["PLACA"])
    if "_RouteSourceId" in data.columns:
        grouped = data.groupby("PLACA")["_RouteSourceId"].nunique()
    else:
        grouped = data.groupby("PLACA").size()
    return {str(placa): int(valor or 0) for placa, valor in grouped.items()}


def _ranking_active_days_by_plate(df_peso: pd.DataFrame) -> dict[str, int]:
    if df_peso.empty or not {"Data", "PLACA"}.issubset(df_peso.columns):
        return {}
    work = df_peso[["Data", "PLACA"]].copy()
    work["Data"] = pd.to_datetime(work["Data"], errors="coerce").dt.normalize()
    work["PLACA"] = work["PLACA"].astype("string").str.strip()
    work = work.dropna(subset=["Data", "PLACA"])
    work = work[work["PLACA"] != ""].drop_duplicates(["Data", "PLACA"])
    if work.empty:
        return {}
    grouped = work.groupby("PLACA")["Data"].nunique()
    return {str(placa): int(days or 0) for placa, days in grouped.items()}


def _ranking_daily_average_costs(
    df_peso: pd.DataFrame,
    daily_average: float,
    value_column: str,
) -> pd.DataFrame:
    columns = ["Data", "Mes", "PLACA", value_column]
    if df_peso.empty or not {"Data", "PLACA"}.issubset(df_peso.columns):
        return pd.DataFrame(columns=columns)

    work = df_peso[["Data", "PLACA"]].copy()
    work["Data"] = pd.to_datetime(work["Data"], errors="coerce").dt.normalize()
    work["PLACA"] = work["PLACA"].astype("string").str.strip()
    work = work.dropna(subset=["Data", "PLACA"])
    work = work[work["PLACA"] != ""].drop_duplicates(["Data", "PLACA"])
    if work.empty:
        return pd.DataFrame(columns=columns)

    work["Mes"] = work["Data"].dt.to_period("M").astype("string")
    work[value_column] = max(float(daily_average or 0.0), 0.0)
    return work[columns].sort_values(["Data", "PLACA"]).reset_index(drop=True)


def _ranking_daily_plate_costs(
    df_peso: pd.DataFrame,
    daily_averages: dict[str, float],
    value_column: str,
) -> pd.DataFrame:
    work = _ranking_daily_average_costs(df_peso, 0.0, value_column)
    if work.empty:
        return work
    work[value_column] = (
        work["PLACA"]
        .map(daily_averages)
        .fillna(0.0)
        .astype("float64")
        .clip(lower=0)
    )
    return work


def _ranking_monthly_shared_costs(
    df_peso_selected: pd.DataFrame,
    df_peso_general: pd.DataFrame,
    monthly_costs: pd.DataFrame,
    *,
    source_column: str = "Valor",
    value_column: str = "Custo",
) -> pd.DataFrame:
    columns = ["Data", "Mes", "PLACA", value_column]
    if monthly_costs.empty or "Mes" not in monthly_costs.columns or source_column not in monthly_costs.columns:
        return pd.DataFrame(columns=columns)

    general_days = _ranking_daily_average_costs(
        df_peso_general,
        0.0,
        value_column,
    )
    selected_days = _ranking_daily_average_costs(
        df_peso_selected,
        0.0,
        value_column,
    )
    if general_days.empty or selected_days.empty:
        return pd.DataFrame(columns=columns)

    salary_data = monthly_costs[["Mes", source_column]].copy()
    salary_data["Mes"] = salary_data["Mes"].astype("string").str.strip()
    salary_data[source_column] = (
        pd.to_numeric(salary_data[source_column], errors="coerce")
        .fillna(0.0)
        .clip(lower=0)
    )
    salary_by_month = salary_data.groupby("Mes")[source_column].sum().to_dict()
    # Cada combinação de placa e data representa um dia trabalhado. Assim, o
    # salário mensal é dividido por toda a atividade da frota, não apenas pela
    # quantidade de datas existentes no calendário.
    general_days_by_month = general_days.groupby("Mes").size().to_dict()
    daily_rate_by_month = {
        str(month): float(salary_by_month.get(str(month), 0.0)) / int(day_count)
        for month, day_count in general_days_by_month.items()
        if day_count
    }

    selected_days["_DailyRate"] = (
        selected_days["Mes"]
        .astype("string")
        .map(daily_rate_by_month)
        .fillna(0.0)
        .astype("float64")
        .clip(lower=0)
    )
    selected_days[value_column] = selected_days["_DailyRate"]
    return selected_days[columns].copy()


def _ranking_freighter_daily_rates(registry: pd.DataFrame | None = None) -> dict[str, float]:
    if registry is None:
        try:
            registry = load_placas()
        except Exception:
            registry = _empty(_PLACAS_COLUMNS)
    required = {"PLACA", "Categoria", "Diaria"}
    if registry.empty or not required.issubset(registry.columns):
        return {}

    work = registry[["PLACA", "Categoria", "Diaria"]].copy()
    work["Categoria"] = work["Categoria"].apply(_normalize_category_value)
    work["Diaria"] = pd.to_numeric(work["Diaria"], errors="coerce").fillna(0.0).clip(lower=0)
    work = work[(work["Categoria"] == "Freteiro") & (work["Diaria"] > 0)].dropna(subset=["PLACA"])
    return {
        str(placa).strip(): float(diaria)
        for placa, diaria in work[["PLACA", "Diaria"]].itertuples(index=False)
        if str(placa).strip()
    }


def _ranking_freighter_daily_costs(
    df_peso: pd.DataFrame,
    daily_rates: dict[str, float] | None = None,
) -> pd.DataFrame:
    columns = ["Data", "Mes", "PLACA", "Diaria", "Custo"]
    if df_peso.empty or not {"Data", "PLACA"}.issubset(df_peso.columns):
        return pd.DataFrame(columns=columns)

    rates = daily_rates if daily_rates is not None else _ranking_freighter_daily_rates()
    if not rates:
        return pd.DataFrame(columns=columns)

    work = df_peso[["Data", "PLACA"]].copy()
    work["Data"] = pd.to_datetime(work["Data"], errors="coerce").dt.normalize()
    work["PLACA"] = work["PLACA"].astype("string").str.strip()
    work = work.dropna(subset=["Data", "PLACA"])
    work = work[(work["PLACA"] != "") & work["PLACA"].isin(rates)].drop_duplicates(["Data", "PLACA"])
    if work.empty:
        return pd.DataFrame(columns=columns)

    work["Mes"] = work["Data"].dt.to_period("M").astype("string")
    work["Diaria"] = work["PLACA"].map(rates).fillna(0.0)
    work["Custo"] = work["Diaria"]
    return work[columns].sort_values(["Data", "PLACA"]).reset_index(drop=True)


def _ranking_route_cost_gain_analysis(
    df_peso: pd.DataFrame,
    df_comb: pd.DataFrame,
    df_manu: pd.DataFrame,
    df_ped: pd.DataFrame,
    df_peso_transport_general: pd.DataFrame,
    df_salarios: pd.DataFrame,
    df_hoteis: pd.DataFrame,
    daily_rates: dict[str, float],
) -> dict:
    """Calcula custo/ganho por rota no período e em cada mês, sem novas consultas."""
    empty_result = {"rotas": [], "mensal": []}
    if df_peso.empty or not {"Data", "Mes", "PLACA"}.issubset(df_peso.columns):
        return empty_result

    peso = df_peso.copy()
    peso["_RotaAnalise"] = _ranking_route_labels(peso)
    peso["Mes"] = peso["Mes"].astype("string").str.strip()
    route_names = sorted(
        {str(route).strip() for route in peso["_RotaAnalise"].dropna().tolist() if str(route).strip()},
        key=str.casefold,
    )
    if not route_names:
        return empty_result

    def _period(df: pd.DataFrame, month: str | None) -> pd.DataFrame:
        if month is None or df.empty or "Mes" not in df.columns:
            return df
        return df.loc[df["Mes"].astype("string").str.strip().eq(str(month))].copy()

    def _sum_value(df: pd.DataFrame, column: str) -> float:
        if df.empty or column not in df.columns:
            return 0.0
        return float(pd.to_numeric(df[column], errors="coerce").fillna(0.0).sum())

    def _scope_rows(month: str | None) -> list[dict]:
        peso_scope = _period(peso, month)
        comb_scope = _period(df_comb, month)
        manu_scope = _period(df_manu, month)
        ped_scope = _period(df_ped, month)
        transport_scope = _period(df_peso_transport_general, month)
        salary_scope = _period(df_salarios, month)
        hotel_scope = _period(df_hoteis, month)
        if peso_scope.empty:
            return []

        day_columns = ["Data", "Mes", "PLACA", "_RotaAnalise"]
        route_days = peso_scope[day_columns].copy()
        route_days["Data"] = pd.to_datetime(route_days["Data"], errors="coerce").dt.normalize()
        route_days["PLACA"] = route_days["PLACA"].astype("string").str.strip()
        route_days = route_days.dropna(subset=["Data", "PLACA", "_RotaAnalise"])
        route_days = route_days[route_days["PLACA"] != ""].drop_duplicates(
            ["Data", "PLACA", "_RotaAnalise"]
        )
        if route_days.empty:
            return []
        route_day_pairs = route_days[["_RotaAnalise", "Data", "PLACA"]].drop_duplicates()

        def _route_plate_costs(df: pd.DataFrame, column: str) -> dict[str, float]:
            if df.empty or not {"Data", "PLACA", column}.issubset(df.columns):
                return {}
            costs = df[["Data", "PLACA", column]].copy()
            costs["Data"] = pd.to_datetime(costs["Data"], errors="coerce").dt.normalize()
            costs["PLACA"] = costs["PLACA"].astype("string").str.strip()
            costs[column] = pd.to_numeric(costs[column], errors="coerce").fillna(0.0)
            costs = costs.dropna(subset=["Data", "PLACA"])
            costs = costs[costs["PLACA"] != ""].groupby(["Data", "PLACA"], as_index=False)[column].sum()
            merged = route_day_pairs.merge(costs, on=["Data", "PLACA"], how="left")
            merged[column] = merged[column].fillna(0.0)
            return {
                str(route): float(value or 0.0)
                for route, value in merged.groupby("_RotaAnalise")[column].sum().items()
            }

        def _route_named_costs(df: pd.DataFrame, column: str) -> dict[str, float]:
            if df.empty or not {"Rota", column}.issubset(df.columns):
                return {}
            costs = df[["Rota", column]].copy()
            costs["_RouteKey"] = costs["Rota"].astype("string").fillna("").str.strip().str.casefold()
            costs[column] = pd.to_numeric(costs[column], errors="coerce").fillna(0.0)
            costs = costs[costs["_RouteKey"] != ""].groupby("_RouteKey", as_index=False)[column].sum()
            route_keys = route_days[["_RotaAnalise"]].drop_duplicates()
            route_keys["_RouteKey"] = route_keys["_RotaAnalise"].astype("string").str.strip().str.casefold()
            merged = route_keys.merge(costs, on="_RouteKey", how="left")
            merged[column] = merged[column].fillna(0.0)
            return {
                str(route): float(value or 0.0)
                for route, value in merged.groupby("_RotaAnalise")[column].sum().items()
            }

        fuel_by_route = _route_named_costs(comb_scope, "Custo")
        toll_by_route = _route_plate_costs(ped_scope, "Custo")

        general_days_by_plate = _ranking_active_days_by_plate(peso_scope)
        maintenance_by_plate = _ranking_sum_by_plate(manu_scope, "Custo")
        maintenance_daily_by_plate = {
            plate: maintenance_by_plate.get(plate, 0.0) / active_days
            for plate, active_days in general_days_by_plate.items()
            if active_days
        }
        route_days["_Maintenance"] = (
            route_days["PLACA"].map(maintenance_daily_by_plate).fillna(0.0).clip(lower=0)
        )
        maintenance_by_route = {
            str(route): float(value or 0.0)
            for route, value in route_days.groupby("_RotaAnalise")["_Maintenance"].sum().items()
        }
        route_days["_Freighter"] = route_days["PLACA"].map(daily_rates).fillna(0.0).clip(lower=0)
        freighter_by_route = {
            str(route): float(value or 0.0)
            for route, value in route_days.groupby("_RotaAnalise")["_Freighter"].sum().items()
        }

        salary_by_route: dict[str, float] = {}
        transport_selected = _ranking_filter_categories(peso_scope, ["Transporte"])
        if not transport_selected.empty:
            selected_transport_days = transport_selected[day_columns].copy()
            selected_transport_days["Data"] = pd.to_datetime(
                selected_transport_days["Data"], errors="coerce"
            ).dt.normalize()
            selected_transport_days["PLACA"] = selected_transport_days["PLACA"].astype("string").str.strip()
            selected_transport_days = selected_transport_days.dropna(
                subset=["Data", "PLACA", "_RotaAnalise"]
            ).drop_duplicates(["Data", "PLACA", "_RotaAnalise"])
            general_transport_days = _ranking_daily_average_costs(transport_scope, 0.0, "Custo")
            salary_data = (
                salary_scope[["Mes", "Valor"]].copy()
                if not salary_scope.empty and {"Mes", "Valor"}.issubset(salary_scope.columns)
                else pd.DataFrame(columns=["Mes", "Valor"])
            )
            if not general_transport_days.empty and not salary_data.empty:
                salary_data["Mes"] = salary_data["Mes"].astype("string").str.strip()
                salary_data["Valor"] = pd.to_numeric(
                    salary_data["Valor"], errors="coerce"
                ).fillna(0.0).clip(lower=0)
                salary_by_month = salary_data.groupby("Mes")["Valor"].sum().to_dict()
                general_days_by_month = general_transport_days.groupby("Mes").size().to_dict()
                salary_daily_by_month = {
                    str(key): float(salary_by_month.get(str(key), 0.0)) / int(day_count)
                    for key, day_count in general_days_by_month.items()
                    if day_count
                }
                selected_transport_days["_Salary"] = (
                    selected_transport_days["Mes"]
                    .astype("string")
                    .map(salary_daily_by_month)
                    .fillna(0.0)
                    .clip(lower=0)
                )
                salary_by_route = {
                    str(route): float(value or 0.0)
                    for route, value in selected_transport_days.groupby("_RotaAnalise")["_Salary"].sum().items()
                }

        hotel_days = _sum_value(hotel_scope, "Dias") if "Dias" in hotel_scope.columns else 0.0
        hotel_daily = _sum_value(hotel_scope, "Valor") / hotel_days if hotel_days else 0.0
        route_day_counts = route_days.groupby("_RotaAnalise").size().to_dict()
        gain_data = peso_scope[["_RotaAnalise", "Valor"]].copy()
        gain_data["Valor"] = pd.to_numeric(gain_data["Valor"], errors="coerce").fillna(0.0)
        gain_by_route = gain_data.groupby("_RotaAnalise")["Valor"].sum().to_dict()

        rows: list[dict] = []
        for route_name in sorted(route_day_counts, key=lambda value: str(value).casefold()):
            route_key = str(route_name)
            gain_total = float(gain_by_route.get(route_name, 0.0) or 0.0)
            cost_total = (
                float(fuel_by_route.get(route_key, 0.0))
                + float(toll_by_route.get(route_key, 0.0))
                + float(maintenance_by_route.get(route_key, 0.0))
                + float(freighter_by_route.get(route_key, 0.0))
                + float(salary_by_route.get(route_key, 0.0))
                + max(hotel_daily, 0.0) * int(route_day_counts.get(route_name, 0) or 0)
            )
            no_gain = gain_total <= 0 and cost_total > 0
            percentage = (cost_total / gain_total * 100) if gain_total > 0 else None
            level = (
                "vermelho"
                if no_gain or (percentage is not None and percentage >= 100)
                else "amarelo"
                if percentage is not None and percentage >= 80
                else "normal"
            )
            rows.append(
                {
                    "rota": route_key,
                    "mes": month,
                    "custo": round(cost_total, 2),
                    "ganho": round(gain_total, 2),
                    "percentual": round(percentage, 2) if percentage is not None else None,
                    "sem_ganho": no_gain,
                    "nivel": level,
                }
            )
        return rows

    months = sorted({str(month).strip() for month in peso["Mes"].dropna().tolist() if str(month).strip()})
    monthly_rows = [row for month in months for row in _scope_rows(month)]
    route_totals: dict[str, dict[str, float]] = {}
    for row in monthly_rows:
        route_name = str(row.get("rota") or "").strip()
        if not route_name:
            continue
        total = route_totals.setdefault(route_name, {"custo": 0.0, "ganho": 0.0})
        total["custo"] += float(row.get("custo") or 0.0)
        total["ganho"] += float(row.get("ganho") or 0.0)
    route_rows: list[dict] = []
    for route_name, totals in route_totals.items():
        cost_total = float(totals["custo"])
        gain_total = float(totals["ganho"])
        no_gain = gain_total <= 0 and cost_total > 0
        percentage = (cost_total / gain_total * 100) if gain_total > 0 else None
        level = (
            "vermelho"
            if no_gain or (percentage is not None and percentage >= 100)
            else "amarelo"
            if percentage is not None and percentage >= 80
            else "normal"
        )
        route_rows.append(
            {
                "rota": route_name,
                "mes": None,
                "custo": round(cost_total, 2),
                "ganho": round(gain_total, 2),
                "percentual": round(percentage, 2) if percentage is not None else None,
                "sem_ganho": no_gain,
                "nivel": level,
            }
        )
    route_rows.sort(
        key=lambda row: (
            bool(row.get("sem_ganho")),
            float(row.get("percentual") or 0.0),
            float(row.get("custo") or 0.0),
        ),
        reverse=True,
    )
    monthly_rows.sort(
        key=lambda row: (
            2 if row.get("nivel") == "vermelho" else 1 if row.get("nivel") == "amarelo" else 0,
            bool(row.get("sem_ganho")),
            float(row.get("percentual") or 0.0),
            str(row.get("mes") or ""),
            str(row.get("rota") or ""),
        ),
        reverse=True,
    )
    return {"rotas": route_rows, "mensal": monthly_rows}


def _ranking_monthly_sum(frames: list[tuple[pd.DataFrame, str]], value_name: str) -> dict:
    monthly: dict[str, float] = defaultdict(float)
    for df, value_col in frames:
        if df.empty or "Mes" not in df.columns or value_col not in df.columns:
            continue
        data = df[["Mes", value_col]].dropna(subset=["Mes"]).copy()
        data[value_col] = pd.to_numeric(data[value_col], errors="coerce")
        data = data.dropna(subset=[value_col])
        for mes_val, value in data.groupby("Mes")[value_col].sum().items():
            key = str(mes_val).strip()
            if key:
                monthly[key] += float(value or 0.0)
    meses = sorted(monthly)
    return {"Mes": meses, value_name: [round(monthly[mes], 3) for mes in meses]}


def _ranking_monthly_km(df_km: pd.DataFrame, _df_comb: pd.DataFrame) -> dict:
    def _monthly_map(df: pd.DataFrame, value_col: str) -> dict[str, float]:
        if df.empty or "Mes" not in df.columns or value_col not in df.columns:
            return {}
        values = pd.to_numeric(df[value_col], errors="coerce")
        data = df.loc[values.notna(), ["Mes"]].copy()
        data[value_col] = values.loc[values.notna()].astype("float64")
        data["Mes"] = data["Mes"].astype("string").str.strip()
        data = data.dropna(subset=["Mes"])
        if data.empty:
            return {}
        grouped = data.groupby("Mes")[value_col].sum()
        return {str(mes): float(value) for mes, value in grouped.items() if pd.notna(value)}

    km_override = _monthly_map(df_km, "Km Rodados")
    meses = sorted(km_override)
    return {"Mes": meses, "Km Rodados": [round(km_override.get(mes, 0.0), 3) for mes in meses]}


def _ranking_weight_dominance_by_route(df: pd.DataFrame, placas: list[str] | None = None) -> dict:
    if df.empty or not {"PLACA", "Peso"}.issubset(df.columns):
        return {"labels": [], "values": [], "route_counts": [], "rotas": []}

    columns = ["PLACA", "Peso"]
    if "Rota" in df.columns:
        columns.insert(0, "Rota")
    work = df[columns].copy()
    work["Rota"] = _ranking_route_labels(work).str.upper()
    work["PLACA"] = work["PLACA"].astype("string").str.strip()
    work["Peso"] = pd.to_numeric(work["Peso"], errors="coerce").fillna(0.0)
    work = work[
        (work["Rota"].notna())
        & (work["Rota"] != "")
        & (work["PLACA"].notna())
        & (work["PLACA"] != "")
        & (work["Peso"] > 0)
    ]
    if work.empty:
        return {"labels": [], "values": [], "route_counts": [], "rotas": []}

    grouped = work.groupby(["Rota", "PLACA"], as_index=False)["Peso"].sum()
    route_totals = grouped.groupby("Rota", as_index=False)["Peso"].sum().rename(columns={"Peso": "PesoRota"})
    grouped = grouped.merge(route_totals, on="Rota", how="left")
    grouped["Participacao"] = grouped.apply(
        lambda row: float(row["Peso"] / row["PesoRota"] * 100) if row["PesoRota"] else 0.0,
        axis=1,
    )
    placas = [str(placa).strip() for placa in (placas or []) if str(placa).strip()]
    if placas:
        selected = grouped[grouped["PLACA"].isin(placas)].copy()
    else:
        selected = grouped.copy()

    if selected.empty:
        return {"labels": [], "values": [], "route_counts": [], "rotas": []}

    by_plate = selected.groupby("PLACA", as_index=False).agg(Peso=("Peso", "sum"), Rotas=("Rota", "count"))
    by_plate = by_plate.sort_values(["Peso", "Rotas", "PLACA"], ascending=[False, False, True])
    routes = selected.sort_values(["Rota", "Peso", "PLACA"], ascending=[True, False, True])
    return {
        "labels": [str(item) for item in by_plate["PLACA"].tolist()],
        "values": [round(float(item), 3) for item in by_plate["Peso"].tolist()],
        "route_counts": [int(item) for item in by_plate["Rotas"].tolist()],
        "rotas": [
            {
                "rota": str(row["Rota"]),
                "placa": str(row["PLACA"]),
                "peso": round(float(row["Peso"]), 3),
                "peso_rota": round(float(row["PesoRota"]), 3),
                "participacao": round(float(row["Participacao"]), 2),
            }
            for _, row in routes.iterrows()
        ],
    }


def _ranking_category_map(*frames: pd.DataFrame) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for df in frames:
        if df.empty or "PLACA" not in df.columns or "Categoria" not in df.columns:
            continue
        for placa, categoria in df[["PLACA", "Categoria"]].dropna().itertuples(index=False):
            placa_key = str(placa).strip()
            if placa_key:
                mapping[placa_key] = str(categoria).strip() or "Transporte"
    try:
        registry = load_placas()
    except Exception:
        registry = _empty(_PLACAS_COLUMNS)
    if not registry.empty and "PLACA" in registry.columns and "Categoria" in registry.columns:
        for placa, categoria in registry[["PLACA", "Categoria"]].dropna().itertuples(index=False):
            placa_key = str(placa).strip()
            if placa_key:
                mapping[placa_key] = str(categoria).strip() or "Transporte"
    return mapping


def data_frota(params: dict | None = None) -> dict:
    params = params or {}
    ano = _parse_int(_param(params, "ano"))
    meses = _parse_mes_list(params.get("mes"))
    categorias_filtro = _ranking_parse_category_list(params.get("categoria"))
    incluir_salario = (
        _truthy_param(params.get("incluir_salario"))
        if "incluir_salario" in params
        else True
    )
    include_transport_salary = incluir_salario and (
        not categorias_filtro
        or any(_normalize_category_value(category) == "Transporte" for category in categorias_filtro)
    )
    incluir_diarias = (
        _truthy_param(params.get("incluir_diarias"))
        if "incluir_diarias" in params
        else True
    )
    include_original_dailies = incluir_diarias and (
        not categorias_filtro
        or any(_normalize_category_value(category) == "Transporte" for category in categorias_filtro)
    )
    incluir_hoteis = _truthy_param(params.get("incluir_hoteis"))
    rotas = _ranking_parse_route_list(params.get("rota"))
    placas = _ranking_parse_plate_list(params.get("placa"))
    ordenar_por = str(_param(params, "ordenar_por") or "total").strip().lower()

    df_comb = _ranking_filter_valid_plates(_apply_plate_categories(load_combustivel()))
    df_manu = _ranking_filter_valid_plates(_apply_plate_categories(load_manutencao()))
    df_ped = _ranking_filter_valid_plates(_apply_plate_categories(load_pedagio()))
    df_km = _ranking_filter_valid_plates(_apply_plate_categories(load_combustivel_km()))
    df_peso_all = _apply_plate_categories(load_peso())
    df_peso = _ranking_filter_valid_plates(df_peso_all)
    df_rodagem_rota = _ranking_filter_valid_plates(_apply_plate_categories(load_rodagem_rota()))
    imported_weight_all, imported_route_km_all, imported_route_context_all = _ranking_imported_route_frames()
    imported_weight_all = _ranking_filter_valid_plates(imported_weight_all)
    imported_route_km_all = _ranking_filter_valid_plates(imported_route_km_all)
    imported_route_context_all = _ranking_filter_valid_plates(imported_route_context_all)
    df_hoteis = _apply_plate_categories(load_hoteis())
    df_salarios_transporte = (
        load_salarios_transporte()
        if include_transport_salary
        else _empty(_SALARIOS_TRANSPORTE_COLUMNS)
    )
    df_diarias_equipe = (
        load_diarias_equipe()
        if include_original_dailies
        else _empty(_DIARIAS_EQUIPE_COLUMNS)
    )
    df_peso_transport_base = _ranking_filter_categories(df_peso, ["Transporte"])

    source_frames = [df_comb, df_manu, df_ped, df_peso]
    categoria_frames = [_ranking_filter_categories(df, categorias_filtro) for df in source_frames]
    df_comb_base, df_manu_base, df_ped_base, df_peso_base = categoria_frames
    df_km_base = _ranking_filter_categories(df_km, categorias_filtro)
    df_rodagem_rota_base = _ranking_filter_categories(df_rodagem_rota, categorias_filtro)
    imported_weight_base = _ranking_filter_categories(imported_weight_all, categorias_filtro)
    imported_route_km_base = _ranking_filter_categories(imported_route_km_all, categorias_filtro)
    imported_route_context_base = _ranking_filter_categories(imported_route_context_all, categorias_filtro)
    df_hoteis_base = _ranking_filter_categories(df_hoteis, categorias_filtro)

    anos_disponiveis: set[int] = set()
    year_frames = [
        df_comb_base,
        df_manu_base,
        df_ped_base,
        df_km_base,
        df_peso_base,
        df_peso_all,
        df_rodagem_rota_base,
        imported_weight_base,
        imported_route_km_base,
    ]
    if incluir_hoteis:
        year_frames.append(df_hoteis_base)
    if include_transport_salary:
        year_frames.append(df_salarios_transporte)
    if include_original_dailies:
        year_frames.append(df_diarias_equipe)
    for df_src in year_frames:
        anos_disponiveis.update(_unique_years(df_src))
        anos_disponiveis.update(df_src.attrs.get("anos_sheets", []))

    month_frames = [
        df_comb_base,
        df_manu_base,
        df_ped_base,
        df_km_base,
        df_peso_base,
        df_peso_all,
        df_rodagem_rota_base,
        imported_weight_base,
        imported_route_km_base,
    ]
    if incluir_hoteis:
        month_frames.append(df_hoteis_base)
    if include_transport_salary:
        month_frames.append(df_salarios_transporte)
    if include_original_dailies:
        month_frames.append(df_diarias_equipe)
    if ano is not None:
        month_frames = [_filter_by_period(df, ano=ano) for df in month_frames]
    month_source = [df[["Mes"]] for df in month_frames if not df.empty and "Mes" in df.columns]
    meses_disponiveis = _unique_sorted(pd.concat(month_source, ignore_index=True), "Mes") if month_source else []

    def _apply_period(df: pd.DataFrame) -> pd.DataFrame:
        if ano is not None:
            df = _filter_by_period(df, ano=ano)
        if meses and "Mes" in df.columns:
            df = df[df["Mes"].isin(meses)]
        return df.copy()

    df_comb = _apply_period(df_comb_base)
    df_comb_metrics = df_comb.copy()
    df_manu = _apply_period(df_manu_base)
    df_ped = _apply_period(df_ped_base)
    df_km = _apply_period(df_km_base)
    df_peso = _apply_period(df_peso_base)
    df_peso_total = _apply_period(df_peso_all)
    df_rodagem_rota = _apply_period(df_rodagem_rota_base)
    imported_weight = _apply_period(imported_weight_base)
    imported_route_km = _apply_period(imported_route_km_base)
    imported_route_context = _apply_period(imported_route_context_base)
    df_peso_transport_general = _apply_period(df_peso_transport_base)
    df_hoteis_period = _apply_period(df_hoteis_base) if incluir_hoteis else df_hoteis_base.iloc[0:0].copy()
    df_salarios_period = (
        _apply_period(df_salarios_transporte)
        if include_transport_salary
        else _empty(_SALARIOS_TRANSPORTE_COLUMNS)
    )
    df_diarias_period = (
        _apply_period(df_diarias_equipe)
        if include_original_dailies and not rotas and not placas
        else _empty(_DIARIAS_EQUIPE_COLUMNS)
    )

    def _route_month_scope(df: pd.DataFrame, active_months: set[str]) -> pd.DataFrame:
        if df.empty or not active_months or "Mes" not in df.columns:
            return df.iloc[0:0].copy()
        month_values = df["Mes"].astype("string").fillna("").str.strip()
        return df.loc[month_values.isin(active_months)].copy()

    route_months_available = {
        str(value).strip()
        for value in imported_weight.get("Mes", pd.Series(dtype="string")).dropna().tolist()
        if str(value).strip()
    }
    route_comb_period = _route_month_scope(df_comb, route_months_available)
    route_manu_period = _route_month_scope(df_manu, route_months_available)
    route_ped_period = _route_month_scope(df_ped, route_months_available)
    route_salary_period = _route_month_scope(df_salarios_period, route_months_available)
    route_hotel_period = _route_month_scope(df_hoteis_period, route_months_available)

    imported_route_keys = {
        str(value).strip().casefold()
        for value in _ranking_route_labels(imported_weight).dropna().tolist()
        if str(value).strip()
    }
    # O filtro de rotas usa exclusivamente a nova base importada por PDF.
    # Peso e Rodagem por rota continuam disponíveis nos painéis antigos, mas
    # não participam das opções nem dos cálculos de uma rota selecionada.
    df_peso_route_eligible = imported_weight.copy()
    route_km_available = imported_route_km.copy()
    df_peso_transport_route_general = _ranking_filter_categories(imported_weight, ["Transporte"])
    general_days_by_plate = _ranking_active_days_by_plate(imported_weight)
    general_maintenance_by_plate = _ranking_sum_by_plate(route_manu_period, "Custo")
    maintenance_daily_by_plate = {
        plate: general_maintenance_by_plate.get(plate, 0.0) / active_days
        for plate, active_days in general_days_by_plate.items()
        if active_days
    }
    general_hotel_total = (
        float(pd.to_numeric(df_hoteis_period.get("Valor"), errors="coerce").fillna(0).sum())
        if incluir_hoteis and "Valor" in df_hoteis_period.columns
        else 0.0
    )
    general_hotel_days = (
        float(pd.to_numeric(df_hoteis_period.get("Dias"), errors="coerce").fillna(0).clip(lower=0).sum())
        if incluir_hoteis and "Dias" in df_hoteis_period.columns
        else 0.0
    )
    general_hotel_reservations = (
        int(df_hoteis_period["Data"].notna().sum())
        if incluir_hoteis and "Data" in df_hoteis_period.columns
        else int(len(df_hoteis_period)) if incluir_hoteis else 0
    )
    hotel_reservation_average = (
        general_hotel_total / general_hotel_reservations
        if general_hotel_reservations
        else 0.0
    )
    hotel_daily_average = (
        general_hotel_total / general_hotel_days
        if general_hotel_days
        else 0.0
    )
    daily_rates = _ranking_freighter_daily_rates()
    historical_fuel_rates = _historical_plate_fuel_rates(df_comb_base, df_km_base)
    route_fuel_costs_all, _imported_fuel_warnings = _route_fuel_costs_from_history(
        imported_route_km,
        historical_fuel_rates,
    )
    route_cost_gain_analysis = _ranking_route_cost_gain_analysis(
        _ranking_filter_plates(df_peso_route_eligible, placas),
        _ranking_filter_plates(route_fuel_costs_all, placas),
        _ranking_filter_plates(route_manu_period, placas),
        _ranking_filter_plates(route_ped_period, placas),
        df_peso_transport_route_general,
        route_salary_period,
        route_hotel_period,
        daily_rates,
    )

    rotas_disponiveis = sorted(
        _ranking_route_labels(df_peso_route_eligible).dropna().unique().tolist()
    )
    route_fuel_warnings: list[str] = list(_imported_fuel_warnings)
    if rotas:
        df_peso = _ranking_filter_routes(df_peso_route_eligible, rotas)
        df_peso_total = df_peso.copy()
        selected_route_months = {
            str(value).strip()
            for value in df_peso.get("Mes", pd.Series(dtype="string")).dropna().tolist()
            if str(value).strip()
        }
        df_manu = _route_month_scope(route_manu_period, selected_route_months)
        df_ped = _route_month_scope(route_ped_period, selected_route_months)
        df_salarios_period = _route_month_scope(route_salary_period, selected_route_months)
        df_hoteis_period = _route_month_scope(route_hotel_period, selected_route_months)
        selected_month_activity = _route_month_scope(imported_weight, selected_route_months)
        selected_days_by_plate = _ranking_active_days_by_plate(selected_month_activity)
        selected_maintenance_by_plate = _ranking_sum_by_plate(df_manu, "Custo")
        maintenance_daily_by_plate = {
            plate: selected_maintenance_by_plate.get(plate, 0.0) / active_days
            for plate, active_days in selected_days_by_plate.items()
            if active_days
        }
        if incluir_hoteis:
            general_hotel_total = (
                float(pd.to_numeric(df_hoteis_period.get("Valor"), errors="coerce").fillna(0).sum())
                if "Valor" in df_hoteis_period.columns
                else 0.0
            )
            general_hotel_days = (
                float(pd.to_numeric(df_hoteis_period.get("Dias"), errors="coerce").fillna(0).clip(lower=0).sum())
                if "Dias" in df_hoteis_period.columns
                else 0.0
            )
            general_hotel_reservations = (
                int(df_hoteis_period["Data"].notna().sum())
                if "Data" in df_hoteis_period.columns
                else int(len(df_hoteis_period))
            )
            hotel_reservation_average = (
                general_hotel_total / general_hotel_reservations
                if general_hotel_reservations
                else 0.0
            )
            hotel_daily_average = (
                general_hotel_total / general_hotel_days
                if general_hotel_days
                else 0.0
            )
        route_plates = (
            sorted(
                {
                    str(value).strip()
                    for value in df_peso.get("PLACA", pd.Series(dtype="string")).dropna().tolist()
                    if _ranking_valid_plate(value)
                }
            )
            if not df_peso.empty
            else []
        )
        if route_plates:
            selected_route_km = _ranking_filter_routes(route_km_available, rotas)
            selected_route_km = _ranking_filter_plates(selected_route_km, route_plates)
            selected_route_km = _ranking_filter_plates(selected_route_km, placas)
            df_comb = _ranking_filter_routes(route_fuel_costs_all, rotas)
            df_comb = _ranking_filter_plates(df_comb, route_plates)
            df_comb = _ranking_filter_plates(df_comb, placas)
            selected_imported = bool(
                imported_route_keys
                & {str(route).strip().casefold() for route in rotas if str(route).strip()}
            )
            if selected_imported:
                route_cost_values = (
                    pd.to_numeric(df_comb["Custo"], errors="coerce").fillna(0.0)
                    if "Custo" in df_comb.columns
                    else pd.Series(dtype="float64")
                )
                if df_comb.empty or not route_cost_values.gt(0).any():
                    route_fuel_warnings.append(
                        "Nenhum custo historico por KM das placas selecionadas pôde ser aplicado às rotas."
                    )
            needs_mileage = (
                "Categoria" in df_peso.columns
                and not _normalize_categoria(df_peso["Categoria"]).eq("freteiro").all()
            )
            if needs_mileage and selected_route_km.empty:
                route_fuel_warnings.append(
                    "Nenhuma rodagem em KM foi cadastrada para as rotas, placas e meses selecionados."
                )
            df_ped = _ranking_filter_route_day_rows(df_ped, df_peso)
            df_comb_metrics = df_comb.copy()
            df_manu = _ranking_filter_plates(df_manu, route_plates)
            df_km = selected_route_km.copy()
        else:
            df_comb = df_comb.iloc[0:0].copy()
            df_ped = df_ped.iloc[0:0].copy()
            df_comb_metrics = df_comb_metrics.iloc[0:0].copy()
            df_manu = df_manu.iloc[0:0].copy()
            df_km = df_km.iloc[0:0].copy()

    plate_source = [
        df[["PLACA"]]
        for df in (df_comb, df_comb_metrics, df_manu, df_ped, df_km, df_peso)
        if not df.empty and "PLACA" in df.columns
    ]
    placas_disponiveis = _unique_sorted(pd.concat(plate_source, ignore_index=True), "PLACA") if plate_source else []
    df_peso_dominancia = _ranking_filter_valid_plates(df_peso_total)

    df_comb = _ranking_filter_plates(df_comb, placas)
    df_comb_metrics = _ranking_filter_plates(df_comb_metrics, placas)
    df_manu = _ranking_filter_plates(df_manu, placas)
    df_ped = _ranking_filter_plates(df_ped, placas)
    df_km = _ranking_filter_plates(df_km, placas)
    df_peso = _ranking_filter_plates(df_peso, placas)
    df_peso_total = _ranking_filter_plates(df_peso_total, placas)
    df_peso_transport_selected = _ranking_filter_categories(df_peso, ["Transporte"])
    dominancia_peso = _ranking_weight_dominance_by_route(df_peso_dominancia, placas)
    route_days_map = _ranking_active_days_by_plate(df_peso) if rotas else {}
    service_days_map = _ranking_active_days_by_plate(df_peso)

    categorias = set()
    for df_src in [*source_frames, imported_weight_all]:
        categorias.update(_unique_sorted(df_src, "Categoria"))

    category_map = _ranking_category_map(
        df_comb_base,
        df_manu_base,
        df_ped_base,
        df_peso_base,
        imported_weight_base,
    )
    total_comb = _ranking_sum_by_plate(df_comb, "Custo")
    if rotas:
        df_manu_costs = _ranking_daily_plate_costs(
            df_peso,
            maintenance_daily_by_plate,
            "Custo",
        )
    else:
        df_manu_costs = df_manu
    total_manu = _ranking_sum_by_plate(df_manu_costs, "Custo")
    total_ped = _ranking_sum_by_plate(df_ped, "Custo")
    peso_map = _ranking_sum_by_plate(df_peso, "Peso")
    valor_peso_map = _ranking_sum_by_plate(df_peso, "Valor")
    df_diarias = (
        _ranking_freighter_daily_costs(df_peso, daily_rates)
        if incluir_diarias
        else pd.DataFrame(columns=["Data", "Mes", "PLACA", "Diaria", "Custo"])
    )
    gasto_diarias_map = _ranking_sum_by_plate(df_diarias, "Custo")
    dias_trabalhados_map = _ranking_count_by_plate(df_diarias)
    salary_activity_base = (
        df_peso_transport_route_general
        if rotas
        else df_peso_transport_general
    )
    df_salario_costs = _ranking_monthly_shared_costs(
        df_peso_transport_selected,
        salary_activity_base,
        df_salarios_period,
    )
    salario_transporte_map = _ranking_sum_by_plate(df_salario_costs, "Custo")
    total_salario_cadastrado = (
        float(pd.to_numeric(df_salarios_period.get("Valor"), errors="coerce").fillna(0).sum())
        if "Valor" in df_salarios_period.columns
        else 0.0
    )
    total_salario_rateado = (
        float(pd.to_numeric(df_salario_costs.get("Custo"), errors="coerce").fillna(0).sum())
        if "Custo" in df_salario_costs.columns
        else 0.0
    )
    salario_nao_rateado = (
        max(total_salario_cadastrado - total_salario_rateado, 0.0)
        if include_transport_salary and not rotas and not placas
        else 0.0
    )
    df_salario_nao_rateado = pd.DataFrame(columns=["Mes", "Custo"])
    if salario_nao_rateado > 0 and not df_salarios_period.empty:
        allocated_by_month = (
            df_salario_costs.groupby("Mes")["Custo"].sum().to_dict()
            if not df_salario_costs.empty
            else {}
        )
        salary_by_month = (
            df_salarios_period.groupby("Mes")["Valor"].sum().to_dict()
        )
        remainder_rows = [
            {
                "Mes": str(month),
                "Custo": max(float(value or 0.0) - float(allocated_by_month.get(month, 0.0)), 0.0),
            }
            for month, value in salary_by_month.items()
            if float(value or 0.0) - float(allocated_by_month.get(month, 0.0)) > 0
        ]
        df_salario_nao_rateado = pd.DataFrame(remainder_rows, columns=["Mes", "Custo"])
    df_hoteis_costs = (
        _ranking_daily_average_costs(df_peso, hotel_daily_average, "Valor")
        if incluir_hoteis and rotas
        else df_hoteis_period
    )
    total_hoteis = (
        float(pd.to_numeric(df_hoteis_costs.get("Valor"), errors="coerce").fillna(0).sum())
        if incluir_hoteis and "Valor" in df_hoteis_costs.columns
        else 0.0
    )
    total_dias_hoteis = (
        float(len(df_hoteis_costs))
        if incluir_hoteis and rotas
        else general_hotel_days
    )
    hoteis_diaria = hotel_daily_average
    mensal_total_frames = [
        (df_comb, "Custo"),
        (df_manu_costs, "Custo"),
        (df_ped, "Custo"),
        (df_diarias, "Custo"),
        (df_salario_costs, "Custo"),
        (df_salario_nao_rateado, "Custo"),
        (df_diarias_period, "Valor"),
    ]
    if incluir_hoteis:
        mensal_total_frames.append((df_hoteis_costs, "Valor"))
    mensal_total = _ranking_monthly_sum(mensal_total_frames, "Valor")
    mensal_ganho = _ranking_monthly_sum([(df_peso_total, "Valor")], "Valor")
    mensal_peso = _ranking_monthly_sum([(df_peso_total, "Peso")], "Peso")
    mensal_km = _ranking_monthly_km(df_km, df_comb_metrics)
    mensal_litros = _ranking_monthly_sum([(df_comb_metrics, "Litros")], "Litros")
    litros_map = _ranking_sum_by_plate(df_comb_metrics, "Litros")
    km_override_map = _ranking_sum_by_plate(df_km, "Km Rodados")
    abastecimentos_map = _ranking_count_by_plate(df_comb_metrics)
    servicos_map = _ranking_count_by_plate(df_manu)
    pedagio_count_map = _ranking_count_by_plate(df_ped)

    placa_set = (
        set(total_comb)
        | set(total_manu)
        | set(total_ped)
        | set(litros_map)
        | set(km_override_map)
        | set(peso_map)
        | set(gasto_diarias_map)
        | set(salario_transporte_map)
    )
    ranking = []
    for placa in sorted(placa_set):
        categoria = category_map.get(placa, "Transporte")
        combustivel_total = total_comb.get(placa, 0.0)
        manutencao_total = total_manu.get(placa, 0.0)
        pedagio_total = total_ped.get(placa, 0.0)
        dias_na_rota = route_days_map.get(placa, 0)
        manutencao_diaria = (manutencao_total / dias_na_rota) if dias_na_rota else 0.0
        peso_total = peso_map.get(placa, 0.0)
        valor_peso_total = valor_peso_map.get(placa, 0.0)
        diaria = daily_rates.get(placa, 0.0) if _normalize_category_value(categoria) == "Freteiro" else 0.0
        dias_trabalhados = dias_trabalhados_map.get(placa, 0)
        dias_servico = service_days_map.get(placa, 0)
        gasto_diarias = gasto_diarias_map.get(placa, 0.0)
        salario_transporte = salario_transporte_map.get(placa, 0.0)
        total = combustivel_total + manutencao_total + pedagio_total + gasto_diarias + salario_transporte
        km_total = km_override_map.get(placa, 0.0)
        litros_total = litros_map.get(placa, 0.0)
        lancamentos = abastecimentos_map.get(placa, 0) + servicos_map.get(placa, 0) + pedagio_count_map.get(placa, 0)
        ranking.append(
            {
                "placa": placa,
                "categoria": categoria,
                "total": round(total, 2),
                "combustivel": round(combustivel_total, 2),
                "manutencao": round(manutencao_total, 2),
                "manutencao_diaria": round(manutencao_diaria, 2),
                "dias_na_rota": dias_na_rota,
                "pedagio": round(pedagio_total, 2),
                "diaria": round(diaria, 2),
                "dias_trabalhados": dias_trabalhados,
                "dias_servico": dias_servico,
                "gasto_diarias": round(gasto_diarias, 2),
                "salario_transporte": round(salario_transporte, 2),
                "peso_total": round(peso_total, 3),
                "valor_peso": round(valor_peso_total, 2),
                "km_total": round(km_total, 2),
                "litros_total": round(litros_total, 2),
                "custo_por_km": round((total / km_total) if km_total else 0.0, 4),
                "combustivel_por_km": round((combustivel_total / km_total) if km_total else 0.0, 4),
                "km_por_litro": round((km_total / litros_total) if litros_total else 0.0, 3),
                "custo_por_litro": round((combustivel_total / litros_total) if litros_total else 0.0, 4),
                "abastecimentos": abastecimentos_map.get(placa, 0),
                "servicos": servicos_map.get(placa, 0),
                "despesas_pedagio": pedagio_count_map.get(placa, 0),
                "lancamentos": lancamentos,
            }
        )

    sort_keys = {
        "total": "total",
        "combustivel": "combustivel",
        "manutencao": "manutencao",
        "pedagio": "pedagio",
        "diarias": "gasto_diarias",
        "peso": "peso_total",
        "valor_entregas": "valor_peso",
        "dias_servico": "dias_servico",
    }
    sort_selection = ordenar_por if ordenar_por in sort_keys else "combustivel"
    sort_key = sort_keys[sort_selection]
    ranking.sort(key=lambda row: (row.get(sort_key, 0.0), row.get("total", 0.0), row.get("placa", "")), reverse=True)
    for index, row in enumerate(ranking, start=1):
        row["rank"] = index

    total_km = sum(row["km_total"] for row in ranking)
    total_litros = sum(row["litros_total"] for row in ranking)
    total_gasto_placas = sum(row["total"] for row in ranking)
    total_salario_transporte = sum(row["salario_transporte"] for row in ranking) + salario_nao_rateado
    total_salario_transporte_dias = (
        int(df_salario_costs.drop_duplicates(["Data", "PLACA"]).shape[0])
        if not df_salario_costs.empty and {"Data", "PLACA"}.issubset(df_salario_costs.columns)
        else 0
    )
    total_diarias_equipe = (
        float(pd.to_numeric(df_diarias_period.get("Valor"), errors="coerce").fillna(0).sum())
        if "Valor" in df_diarias_period.columns
        else 0.0
    )
    total_gasto = total_gasto_placas + total_hoteis + salario_nao_rateado + total_diarias_equipe
    total_placas = len(ranking)
    total_dias_na_rota = sum(row["dias_na_rota"] for row in ranking)
    total_manutencao = sum(row["manutencao"] for row in ranking)
    total_combustivel = sum(row["combustivel"] for row in ranking)
    total_pedagio_operacional = _ranking_type_total(df_ped, "Pedágio")
    custo_frota_parada = _ranking_stationary_fleet_cost(df_ped)
    total_peso_filtrado = sum(row["peso_total"] for row in ranking)
    total_peso_geral = (
        float(pd.to_numeric(df_peso_total.get("Peso"), errors="coerce").fillna(0).sum())
        if "Peso" in df_peso_total.columns
        else 0.0
    )
    total_entregas = (
        int(pd.to_numeric(df_peso_total["_DeliveryCount"], errors="coerce").fillna(1).sum())
        if "_DeliveryCount" in df_peso_total.columns
        else int(len(df_peso_total))
    )
    total_dias_servico = sum(row["dias_servico"] for row in ranking)
    peso_sem_rota = (
        float(
            pd.to_numeric(
                df_peso_total.loc[_ranking_route_labels(df_peso_total) == _RANKING_NO_ROUTE_LABEL, "Peso"],
                errors="coerce",
            )
            .fillna(0)
            .sum()
        )
        if "Peso" in df_peso_total.columns
        else 0.0
    )
    periodos_media = (
        selected_route_months
        if rotas
        else set(meses) if meses else {str(mes) for mes in meses_disponiveis if str(mes).strip()}
    )
    total_meses = len(periodos_media)

    return {
        "anos": sorted(anos_disponiveis),
        "meses": meses_disponiveis,
        "categorias": sorted(categorias),
        "rotas": rotas_disponiveis,
        "placas": placas_disponiveis,
        "ordenar_por": sort_selection,
        "ranking": ranking,
        "custo_ganho_rotas": route_cost_gain_analysis,
        "avisos_rodagem_rota": route_fuel_warnings,
        "dominancia_peso": dominancia_peso,
        "mensal_total": mensal_total,
        "ganho_mensal": mensal_ganho,
        "peso_mensal": mensal_peso,
        "km_mensal": mensal_km,
        "litros_mensal": mensal_litros,
        "totais": {
            "placas": total_placas,
            "total": round(total_gasto, 2),
            "custo_frota_parada": round(custo_frota_parada, 2),
            "media_mensal": round((total_gasto / total_meses) if total_meses else 0.0, 2),
            "combustivel": round(total_combustivel, 2),
            "manutencao": round(total_manutencao, 2),
            "manutencao_diaria": round((total_manutencao / total_dias_na_rota) if total_dias_na_rota else 0.0, 2),
            "dias_na_rota": total_dias_na_rota,
            "pedagio": round(sum(row["pedagio"] for row in ranking), 2),
            "pedagio_operacional": round(total_pedagio_operacional, 2),
            "gasto_diarias": round(sum(row["gasto_diarias"] for row in ranking), 2),
            "diarias_equipe": round(total_diarias_equipe, 2),
            "salario_transporte": round(total_salario_transporte, 2),
            "salario_transporte_dias": total_salario_transporte_dias,
            "dias_trabalhados": sum(row["dias_trabalhados"] for row in ranking),
            "hoteis": round(total_hoteis, 2),
            "hoteis_diaria": round(hoteis_diaria, 2),
            "dias_hoteis": round(total_dias_hoteis, 2),
            "hoteis_reservas": general_hotel_reservations,
            "hoteis_media_reserva": round(hotel_reservation_average, 2),
            "inclui_hoteis": incluir_hoteis,
            "inclui_diarias": incluir_diarias,
            "inclui_salario": include_transport_salary,
            "peso_total": round(total_peso_geral, 3),
            "peso_total_filtrado": round(total_peso_filtrado, 3),
            "peso_sem_rota": round(peso_sem_rota, 3),
            "entregas": total_entregas,
            "dias_servico": total_dias_servico,
            "valor_peso": round(sum(row["valor_peso"] for row in ranking), 2),
            "km_total": round(total_km, 2),
            "litros_total": round(total_litros, 2),
            "custo_por_km": round((total_gasto / total_km) if total_km else 0.0, 4),
            "km_por_litro": round((total_km / total_litros) if total_litros else 0.0, 3),
            "lancamentos": sum(row["lancamentos"] for row in ranking),
        },
    }


def _warm_data_caches(*, blocking: bool = False) -> None:
    loaders = (
        (load_combustivel, "combustível"),
        (load_manutencao, "manutenção"),
        (load_pneus, "pneus"),
        (load_hoteis, "hotéis"),
        # Alertas Vex é carregado somente ao abrir a página de Alertas.
        (load_pedagio, "pedágio/seguro/IPVA"),
        (load_aluguel_veiculos, "aluguel de veículos Vex"),
        (load_peso, "peso"),
        (load_rodagem_rota, "rodagem por rota"),
        (load_salarios_transporte, "salários do transporte"),
        (load_velocidade, "velocidade"),
    )

    def _run() -> None:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(loaders)) as pool:
            future_map = {pool.submit(loader): label for loader, label in loaders}
            for future, label in future_map.items():
                try:
                    future.result()
                except Exception as exc:  # pragma: no cover
                    print(f"Aviso: não foi possível pré-carregar {label} ({exc})")

    if blocking:
        _run()
    else:
        threading.Thread(target=_run, daemon=True).start()


if os.environ.get("JR_SKIP_WARM_CACHE", "").strip().lower() not in {"1", "true", "yes"}:
    _warm_data_caches(blocking=os.environ.get("WARM_CACHE_SYNC", "").strip().lower() in {"1", "true", "yes"})


def _safe_total(
    loader,
    aggregator,
    key: str,
    value_col: str | None = None,
    *,
    ano: int | None = None,
    mes: int | None = None,
    meses: list[int] | None = None,
) -> dict:
    try:
        df = loader()
    except Exception as exc:  # pragma: no cover
        return {"status": "erro", "motivo": str(exc), "valor": None, "categorias": None, "anos_sheets": []}

    periodos_disponiveis: list[str] = []
    anos_sheets = df.attrs.get("anos_sheets", [])
    if "Mes" in df.columns:
        period_series = pd.to_datetime(df["Mes"], errors="coerce").dt.to_period("M")
        periodos_disponiveis = sorted({str(periodo) for periodo in period_series.dropna().unique()})

    df = _filter_by_period(df, ano=ano, mes=mes, meses=meses or [])
    try:
        resumo = aggregator(df)
    except Exception as exc:  # pragma: no cover
        return {"status": "erro", "motivo": str(exc), "valor": None, "categorias": None, "anos_sheets": anos_sheets}

    valor = float(resumo.get(key, 0.0)) if resumo else 0.0
    categorias = None
    if value_col and value_col in df.columns and "Categoria" in df.columns:
        df_categoria = df.copy()
        df_categoria[value_col] = pd.to_numeric(df_categoria[value_col], errors="coerce")
        grupos = (
            df_categoria.groupby(
                df_categoria["Categoria"].astype("string").str.strip().str.title().replace({"": "Outros"}).fillna("Outros")
            )[value_col].sum()
        )
        if not grupos.empty:
            categorias = {categoria: float(valor_cat) for categoria, valor_cat in grupos.items() if pd.notna(valor_cat)}

    return {
        "status": "ok",
        "motivo": None,
        "valor": valor,
        "categorias": categorias,
        "periodos": periodos_disponiveis,
        "anos_sheets": anos_sheets,
    }


def _overview_km_totals(*, ano: int | None = None, mes: int | None = None, meses: list[int] | None = None) -> dict[str, float]:
    try:
        df_km = _apply_plate_categories(load_combustivel_km())
        df_km = _filter_by_period(df_km, ano=ano, mes=mes, meses=meses or [])
    except Exception:
        df_km = _empty(_COMBUSTIVEL_KM_COLUMNS)
    if df_km.empty or "Km Rodados" not in df_km:
        return {"total": 0.0, "transporte": 0.0, "vex": 0.0}

    work = df_km.copy()
    work["Km Rodados"] = pd.to_numeric(work["Km Rodados"], errors="coerce").fillna(0.0)
    if "Categoria" not in work.columns:
        work["Categoria"] = "Transporte"
    categorias = _normalize_categoria(work["Categoria"])
    return {
        "total": float(work["Km Rodados"].sum()),
        "transporte": float(work.loc[categorias == "transporte", "Km Rodados"].sum()),
        "vex": float(work.loc[categorias == "vex", "Km Rodados"].sum()),
    }


def _overview_vex_total(*, ano: int | None = None, mes: int | None = None, meses: list[int] | None = None) -> float:
    """Calcula o total Vex com a mesma regra usada no dashboard Vex."""
    source_loaders = (
        lambda: _only_registered_category(load_combustivel(), "Vex"),
        lambda: _only_registered_category(load_manutencao(), "Vex"),
        lambda: _only_registered_category(load_pedagio(), "Vex"),
        lambda: _expand_aluguel_periods(load_aluguel_veiculos()),
    )
    total = 0.0
    for load_source in source_loaders:
        try:
            frame = load_source()
        except Exception:
            continue
        frame = _filter_by_period(frame, ano=ano, mes=mes, meses=meses or [])
        if "Custo" in frame.columns:
            total += float(pd.to_numeric(frame["Custo"], errors="coerce").sum())
    return total


def _overview_transport_labor_totals(
    *,
    ano: int | None = None,
    mes: int | None = None,
    meses: list[int] | None = None,
) -> dict[str, object]:
    try:
        salarios = load_salarios_transporte()
    except Exception:
        salarios = _empty(_SALARIOS_TRANSPORTE_COLUMNS)

    periodos = (
        {
            str(periodo)
            for periodo in pd.to_datetime(salarios.get("Mes"), errors="coerce").dt.to_period("M").dropna().unique()
        }
        if "Mes" in salarios.columns
        else set()
    )
    salarios = _filter_by_period(salarios, ano=ano, mes=mes, meses=meses or [])
    salario_total = (
        float(pd.to_numeric(salarios.get("Valor"), errors="coerce").fillna(0.0).clip(lower=0).sum())
        if "Valor" in salarios.columns
        else 0.0
    )

    try:
        peso = load_peso()
        peso = _filter_by_period(peso, ano=ano, mes=mes, meses=meses or [])
        diarias = _ranking_freighter_daily_costs(peso)
    except Exception:
        diarias = pd.DataFrame(columns=["Data", "Mes", "PLACA", "Diaria", "Custo"])
    custo_freteiros = (
        float(pd.to_numeric(diarias.get("Custo"), errors="coerce").fillna(0.0).clip(lower=0).sum())
        if "Custo" in diarias.columns
        else 0.0
    )
    return {
        "salario_transporte": salario_total,
        "custo_freteiros": custo_freteiros,
        "periodos": sorted(periodos),
    }


def _overview_transport_operating_total(
    *,
    ano: int | None = None,
    mes: int | None = None,
    meses: list[int] | None = None,
) -> float:
    categories = ["Transporte", "Freteiro"]
    total = 0.0
    sources = (
        (load_combustivel, "Custo", True),
        (load_manutencao, "Custo", True),
        (load_pedagio, "Custo", True),
        (load_hoteis, "Valor", False),
    )
    for loader, value_column, requires_plate in sources:
        try:
            data = _apply_plate_categories(loader())
            if requires_plate:
                data = _ranking_filter_valid_plates(data)
            data = _ranking_filter_categories(data, categories)
            data = _filter_by_period(data, ano=ano, mes=mes, meses=meses or [])
        except Exception:
            continue
        if value_column not in data.columns:
            continue
        total += float(
            pd.to_numeric(data[value_column], errors="coerce")
            .fillna(0.0)
            .clip(lower=0)
            .sum()
        )
    return total


def _overview_transport_ranking_total(
    *,
    ano: int | None = None,
    meses: list[int] | None = None,
    periodos: list[str] | None = None,
    fallback: float = 0.0,
) -> float:
    return _overview_transport_ranking_totals(
        ano=ano,
        meses=meses,
        periodos=periodos,
        fallback=fallback,
    )["total"]


def _overview_transport_ranking_totals(
    *,
    ano: int | None = None,
    meses: list[int] | None = None,
    periodos: list[str] | None = None,
    fallback: float = 0.0,
) -> dict[str, float]:
    meses = meses or []
    periodos = periodos or []
    ranking_months: list[str] = []
    if meses:
        if ano is not None:
            ranking_months = [f"{ano}-{month:02d}" for month in meses]
        else:
            selected_months = set(meses)
            ranking_months = [
                period
                for period in periodos
                if "-" in period and int(period.split("-")[1]) in selected_months
            ]

    params: dict[str, object] = {
        "categoria": ["Transporte", "Freteiro"],
        "incluir_hoteis": True,
    }
    if ano is not None:
        params["ano"] = ano
    if ranking_months:
        params["mes"] = ranking_months

    try:
        ranking_totals = data_frota(params).get("totais") or {}
        return {
            "total": float(ranking_totals.get("total") or 0.0),
            "ganho_entregas": float(ranking_totals.get("valor_peso") or 0.0),
        }
    except Exception:
        return {"total": float(fallback), "ganho_entregas": 0.0}


def compute_overview_totals(*, ano: int | None = None, mes: int | None = None, meses_lista: list[int] | None = None) -> dict:
    ano = _parse_int(ano)
    mes = _parse_int(mes, min_value=1, max_value=12)
    meses_lista = list(meses_lista or [])
    if mes is not None and mes not in meses_lista:
        meses_lista.append(mes)

    areas = {
        "combustivel": (load_combustivel, agg_combustivel, "custo_total", "Custo", True),
        "manutencao": (load_manutencao, agg_manutencao, "custo_total", "Custo", True),
        "hoteis": (load_hoteis, agg_hoteis, "valor_total", "Valor", True),
        "pedagio": (load_pedagio, agg_pedagio, "custo_total", "Custo", True),
        "aluguel_veiculos": (load_aluguel_veiculos, agg_aluguel_veiculos, "custo_total", "Custo", True),
        "peso": (load_peso, agg_peso, "peso_total", "Peso", False),
    }

    overview_cache_datasets = (
        "combustivel",
        "combustivel_km",
        "manutencao",
        "hoteis",
        "pedagio",
        "aluguel_veiculos",
        "peso",
        "placas",
        "salarios_transporte",
    )
    chave_cache = tuple(_CACHE_MAP[nome]["mtime"] for nome in overview_cache_datasets)
    use_cache = ano is None and mes is None and not meses_lista
    if use_cache and _OVERVIEW_CACHE["mtimes"] == chave_cache and _OVERVIEW_CACHE["dados"] is not None:
        return _OVERVIEW_CACHE["dados"]

    detalhes = {}
    total_geral = 0.0
    segmento_totais = defaultdict(float)
    periodos_unicos: set[str] = set()
    anos_extra: set[int] = set()
    max_workers = len(areas)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(_safe_total, loader, aggregator, chave, valor_col, ano=ano, mes=mes, meses=meses_lista): nome
            for nome, (loader, aggregator, chave, valor_col, _is_money) in areas.items()
        }
        for future in concurrent.futures.as_completed(future_map):
            nome = future_map[future]
            is_money_area = areas[nome][4]
            resultado = future.result()
            detalhes[nome] = resultado
            if is_money_area and resultado["valor"] is not None:
                total_geral += resultado["valor"]
            if is_money_area:
                for categoria, valor in (resultado.get("categorias") or {}).items():
                    segmento_totais[categoria] += valor
            for periodo in resultado.get("periodos") or []:
                if periodo:
                    periodos_unicos.add(periodo)
            for ano_sheet in resultado.get("anos_sheets") or []:
                try:
                    anos_extra.add(int(ano_sheet))
                except (TypeError, ValueError):
                    continue

    segmentos_dict = {categoria: float(valor) for categoria, valor in segmento_totais.items()}
    periodos_ordenados = sorted(periodos_unicos)
    anos_disponiveis = sorted({int(p.split("-")[0]) for p in periodos_ordenados if "-" in p})
    if anos_extra:
        anos_disponiveis = sorted(set(anos_disponiveis) | anos_extra)
    periodos_base = periodos_ordenados
    if ano is not None:
        periodos_base = [periodo for periodo in periodos_ordenados if periodo.startswith(f"{ano}-")]
    meses_disponiveis = sorted({int(p.split("-")[1]) for p in periodos_base if "-" in p})

    detalhes["peso_total"] = float((detalhes.get("peso") or {}).get("valor") or 0.0)
    km_totais = _overview_km_totals(ano=ano, mes=mes, meses=meses_lista)
    detalhes["km_total"] = km_totais["total"]
    detalhes["km_transporte"] = km_totais["transporte"]
    detalhes["km_vex"] = km_totais["vex"]
    labor_totals = _overview_transport_labor_totals(
        ano=ano,
        mes=mes,
        meses=meses_lista,
    )
    periodos_unicos.update(labor_totals.get("periodos") or [])
    periodos_ordenados = sorted(periodos_unicos)
    anos_disponiveis = sorted({int(p.split("-")[0]) for p in periodos_ordenados if "-" in p})
    if anos_extra:
        anos_disponiveis = sorted(set(anos_disponiveis) | anos_extra)
    periodos_base = periodos_ordenados
    if ano is not None:
        periodos_base = [periodo for periodo in periodos_ordenados if periodo.startswith(f"{ano}-")]
    meses_disponiveis = sorted({int(p.split("-")[1]) for p in periodos_base if "-" in p})
    salario_transporte = float(labor_totals.get("salario_transporte") or 0.0)
    custo_freteiros = float(labor_totals.get("custo_freteiros") or 0.0)
    total_transporte_operacional = _overview_transport_operating_total(
        ano=ano,
        mes=mes,
        meses=meses_lista,
    )
    detalhes["segmentos"] = segmentos_dict
    detalhes["salario_transporte"] = salario_transporte
    detalhes["custo_freteiros"] = custo_freteiros
    detalhes["total_transporte_operacional"] = total_transporte_operacional
    total_transporte_fallback = total_transporte_operacional + salario_transporte + custo_freteiros
    ranking_totals = _overview_transport_ranking_totals(
        ano=ano,
        meses=meses_lista,
        periodos=periodos_ordenados,
        fallback=total_transporte_fallback,
    )
    total_transporte = float(ranking_totals.get("total") or 0.0)
    ganho_entregas = float(ranking_totals.get("ganho_entregas") or 0.0)
    # O detalhamento de categorias do aluguel era calculado sobre as linhas
    # brutas, enquanto o dashboard Vex expande cada locação para todos os
    # meses do período. Use a mesma regra do dashboard para os dois totais.
    total_vex = _overview_vex_total(ano=ano, mes=mes, meses=meses_lista)
    segmentos_dict["Vex"] = total_vex
    total_geral = total_transporte + total_vex
    detalhes["total_transporte"] = total_transporte
    detalhes["total_vex"] = total_vex
    detalhes["total_geral"] = total_geral
    detalhes["ganho_entregas"] = ganho_entregas
    detalhes["custo_sobre_ganho_percentual"] = (
        total_geral / ganho_entregas * 100
        if ganho_entregas > 0
        else None
    )
    detalhes["periodos_disponiveis"] = periodos_ordenados
    detalhes["anos_disponiveis"] = anos_disponiveis
    detalhes["meses_disponiveis"] = meses_disponiveis
    detalhes["filtro"] = {"ano": ano, "mes": mes, "meses": meses_lista}

    if use_cache:
        _OVERVIEW_CACHE["mtimes"] = tuple(_CACHE_MAP[nome]["mtime"] for nome in overview_cache_datasets)
        _OVERVIEW_CACHE["dados"] = detalhes
    return detalhes


def data_overview(params: dict | None = None) -> dict:
    params = params or {}
    ano = _parse_int(_param(params, "ano"))
    meses_lista = _parse_mes_int_list(params.get("mes"))
    mes = None if meses_lista else _parse_int(_param(params, "mes"), min_value=1, max_value=12)
    return compute_overview_totals(ano=ano, mes=mes, meses_lista=meses_lista)


def data_overview_options(params: dict | None = None) -> dict:
    params = params or {}
    ano = _parse_int(_param(params, "ano"))
    sources = (
        (load_combustivel, True),
        (load_manutencao, True),
        (load_hoteis, True),
        (load_pedagio, True),
        (load_aluguel_veiculos, True),
        (load_peso, True),
        (load_salarios_transporte, False),
    )
    periodos: set[str] = set()
    anos_extra: set[int] = set()

    def _source_periods(source) -> tuple[set[str], set[int]]:
        loader, include_sheet_years = source
        try:
            data = loader()
        except Exception:
            return set(), set()
        source_periods: set[str] = set()
        if "Mes" in data.columns:
            parsed = pd.to_datetime(data["Mes"], errors="coerce").dt.to_period("M")
            source_periods = {str(period) for period in parsed.dropna().unique()}
        source_years: set[int] = set()
        for value in data.attrs.get("anos_sheets", []) if include_sheet_years else []:
            try:
                source_years.add(int(value))
            except (TypeError, ValueError):
                continue
        return source_periods, source_years

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(sources)) as pool:
        for source_periods, source_years in pool.map(_source_periods, sources):
            periodos.update(source_periods)
            anos_extra.update(source_years)

    periodos_ordenados = sorted(periodos)
    anos_disponiveis = sorted(
        {int(period.split("-")[0]) for period in periodos_ordenados if "-" in period}
        | anos_extra
    )
    periodos_base = (
        [period for period in periodos_ordenados if period.startswith(f"{ano}-")]
        if ano is not None
        else periodos_ordenados
    )
    meses_disponiveis = sorted(
        {int(period.split("-")[1]) for period in periodos_base if "-" in period}
    )
    meses_por_ano = {
        str(year): sorted(
            {
                int(period.split("-")[1])
                for period in periodos_ordenados
                if period.startswith(f"{year}-")
            }
        )
        for year in anos_disponiveis
    }
    return {
        "anos_disponiveis": anos_disponiveis,
        "meses_disponiveis": meses_disponiveis,
        "meses_por_ano": meses_por_ano,
    }


def main() -> None:
    from streamlit_app import main as streamlit_main

    os.environ.setdefault("JR_SKIP_WARM_CACHE", "1")
    streamlit_main()


if __name__ == "__main__":
    main()
