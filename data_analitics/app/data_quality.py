"""Запуск проверок качества и сохранение результатов в PostgreSQL."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timezone
from uuid import uuid4

import psycopg2
from clickhouse_connect.driver.exceptions import ClickHouseError
from psycopg2.extras import Json, execute_values
from urllib3.exceptions import HTTPError

from app.clickhouse_transfer import get_ch_client
from app.etl import apply_sql_file, get_db_connection


@dataclass(frozen=True)
class Rule:
    code: str
    name: str
    layer: str
    query: str
    fields: tuple[str, ...]
    condition: str
    cause: str
    period: bool = True


RULES = (
    Rule(
        "source_weekday", "Соответствие даты дню недели", "SOURCE",
        """
        SELECT count(*), count(*) FILTER (WHERE
            lower(btrim(day)) IS DISTINCT FROM
            (ARRAY['monday', 'tuesday', 'wednesday', 'thursday', 'friday',
                   'saturday', 'sunday'])[extract(isodow FROM dt)::int]
        )
        FROM source.music_tracks
        """,
        ("строк SOURCE", "строк с нарушением"),
        "День недели соответствует дате dt во всех строках.",
        "Проверьте генерацию dt при загрузке CSV и значения Day в источнике.",
        period=False,
    ),
    Rule(
        "staging_count", "Количество строк SOURCE и STAGING", "STAGING",
        """
        SELECT (SELECT count(*) FROM source.music_tracks),
               (SELECT count(*) FROM staging.music_tracks)
        """,
        ("строк SOURCE", "строк STAGING"),
        "После полной загрузки количество строк в SOURCE и STAGING совпадает.",
        "Возможные причины: неполная загрузка STAGING или изменение SOURCE после переноса.",
        period=False,
    ),
    Rule(
        "ods_required", "Заполненность обязательных атрибутов", "ODS",
        """
        SELECT count(*), count(*) FILTER (WHERE
            nullif(btrim(user_id), '') IS NULL OR nullif(btrim(track_name), '') IS NULL OR
            nullif(btrim(artist_name), '') IS NULL OR nullif(btrim(genre_name), '') IS NULL OR
            nullif(btrim(city_name), '') IS NULL OR nullif(btrim(day_of_week), '') IS NULL OR
            listen_time IS NULL OR dt IS NULL
        )
        FROM ods.music_tracks
        WHERE dt BETWEEN %(p_sdt)s AND %(p_edt)s
        """,
        ("строк ODS", "строк с нарушением"),
        "В обязательных атрибутах нет NULL и пустых строк. Значение unknown допустимо.",
        "Проверьте обработку пропусков и загрузки, выполненные в обход ETL.",
    ),
    Rule(
        "ods_duplicates", "Дубликаты событий прослушивания", "ODS",
        """
        SELECT coalesce(sum(row_count), 0)::bigint,
               coalesce(sum(row_count - 1), 0)::bigint
        FROM (
            SELECT count(*) AS row_count
            FROM ods.music_tracks
            WHERE dt BETWEEN %(p_sdt)s AND %(p_edt)s
            GROUP BY user_id, track_name, artist_name, genre_name, city_name, listen_time, dt
        ) AS events
        """,
        ("строк ODS", "лишних строк"),
        "Для каждого ключа события есть ровно одна строка.",
        "Возможные причины: повторная загрузка или изменение ключа дедупликации ODS.",
    ),
    Rule(
        "dds_references", "Ссылки фактов на измерения", "DDS",
        """
        SELECT count(*), count(*) FILTER (WHERE t.track_id IS NULL OR u.user_id IS NULL
                   OR c.city_id IS NULL OR tm.time_id IS NULL
                   OR a.artist_id IS NULL OR g.genre_id IS NULL),
               count(*) FILTER (WHERE t.track_id IS NULL),
               count(*) FILTER (WHERE u.user_id IS NULL),
               count(*) FILTER (WHERE c.city_id IS NULL),
               count(*) FILTER (WHERE tm.time_id IS NULL),
               count(*) FILTER (WHERE t.track_id IS NOT NULL AND a.artist_id IS NULL),
               count(*) FILTER (WHERE t.track_id IS NOT NULL AND g.genre_id IS NULL)
        FROM dds.fact_listens f
        LEFT JOIN dds.dim_tracks t ON t.track_id = f.track_id
        LEFT JOIN dds.dim_users u ON u.user_id = f.user_id
        LEFT JOIN dds.dim_cities c ON c.city_id = f.city_id
        LEFT JOIN dds.dim_time tm ON tm.time_id = f.time_id
        LEFT JOIN dds.dim_artists a ON a.artist_id = t.artist_id
        LEFT JOIN dds.dim_genres g ON g.genre_id = t.genre_id
        WHERE f.dt BETWEEN %(p_sdt)s AND %(p_edt)s
        """,
        ("фактов DDS", "фактов с нарушением", "без трека", "без пользователя", "без города",
         "без времени", "с треком без исполнителя", "с треком без жанра"),
        "У каждого факта разрешаются прямые ссылки и ссылки трека на артиста и жанр.",
        "Проверьте порядок загрузки измерений и состояние ограничений внешних ключей.",
    ),
    Rule(
        "dm_consistency", "Согласованность витрин PostgreSQL и ClickHouse", "DM",
        """
        SELECT count(*), coalesce(sum(listens_count), 0)
        FROM mart.city_genre_popularity
        WHERE dt BETWEEN %(p_sdt)s AND %(p_edt)s
        """,
        ("строк PostgreSQL", "прослушиваний PostgreSQL", "строк ClickHouse", "прослушиваний ClickHouse"),
        "За выбранный период совпадают количество строк и сумма прослушиваний.",
        "Возможные причины: задержка переноса, неполная выгрузка или устаревшие строки витрины.",
    ),
)

CH_MART_QUERY = """
    SELECT count(), sum(listens_count)
    FROM city_genre_popularity FINAL
    WHERE dt BETWEEN {p_sdt:Date} AND {p_edt:Date}
"""


def evaluate(rule, values, dates):
    if rule.code == "dm_consistency":
        with closing(get_ch_client()) as client:
            target = client.query(CH_MART_QUERY, parameters=dates).result_rows[0]
        actual = dict(zip(rule.fields, map(int, (*values, *target))))
        if values[0] == target[0] == 0:
            return actual, "not_executed", "В обеих витринах за период нет данных."
        passed = values == tuple(target)
    else:
        actual = dict(zip(rule.fields, values))
        if values[0] == 0:
            return actual, "not_executed", "В проверяемой выборке нет данных."
        passed = values[0] == values[1] if rule.code == "staging_count" else values[1] == 0

    return actual, "passed" if passed else "failed", rule.condition if passed else rule.cause


def collect_results(cursor, run_id, dates, run_label):
    for rule in RULES:
        executed_at = datetime.now(timezone.utc)
        actual = None
        cursor.execute("SAVEPOINT quality_check")
        try:
            cursor.execute(rule.query, dates if rule.period else None)
            values = cursor.fetchone()
            actual = dict(zip(rule.fields, map(int, values)))
            actual, status, details = evaluate(rule, values, dates)
        except psycopg2.Error as error:
            cursor.execute("ROLLBACK TO SAVEPOINT quality_check")
            status = "not_executed"
            details = "Ошибка PostgreSQL. " + (error.diag.message_primary or type(error).__name__)
        except (ClickHouseError, HTTPError, OSError) as error:
            status = "not_executed"
            details = f"Не удалось прочитать витрину ClickHouse ({type(error).__name__})."
        cursor.execute("RELEASE SAVEPOINT quality_check")
        yield (
            run_id, executed_at, rule.code, rule.name, rule.layer,
            dates["p_sdt"] if rule.period else None, dates["p_edt"] if rule.period else None,
            Json(actual) if actual is not None else None, status, details, run_label,
        )


def run_quality_checks(p_sdt: date, p_edt: date, run_label: str = "Ручной запуск"):
    """Читает данные в одном снимке PostgreSQL и сохраняет запуск одной транзакцией."""
    if p_sdt > p_edt:
        raise ValueError("Дата начала должна быть не позже даты окончания.")

    apply_sql_file("05_quality_results.sql")
    run_id = str(uuid4())
    dates = {"p_sdt": p_sdt, "p_edt": p_edt}
    with closing(get_db_connection()) as conn:
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
        with conn, conn.cursor() as cursor:
            rows = list(collect_results(cursor, run_id, dates, run_label))
        conn.set_session(isolation_level="READ COMMITTED", readonly=False)
        with conn, conn.cursor() as cursor:
            execute_values(cursor, """
                INSERT INTO quality.check_results (
                    run_id, executed_at, check_code, check_name, layer,
                    p_sdt, p_edt, actual, status, details, run_label
                ) VALUES %s
            """, rows)

    return run_id, Counter(row[8] for row in rows)


def main():
    parser = argparse.ArgumentParser(description="Запуск проверок качества после завершения загрузок")
    parser.add_argument("--p-sdt", required=True, type=date.fromisoformat)
    parser.add_argument("--p-edt", required=True, type=date.fromisoformat)
    parser.add_argument("--label", default="Ручной запуск")
    args = parser.parse_args()
    if args.p_sdt > args.p_edt:
        parser.error("--p-sdt должна быть не позже --p-edt")
    run_id, counts = run_quality_checks(args.p_sdt, args.p_edt, args.label)
    print(f"Запуск {run_id}: " + ", ".join(
        f"{status}={counts[status]}" for status in ("passed", "failed", "not_executed")
    ))


if __name__ == "__main__":
    main()
