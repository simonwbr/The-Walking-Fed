"""Orchestration scaffold for the Walking Fed batch pipeline.
"""

from datetime import datetime, timedelta, timezone

from airflow.providers.standard.operators.empty import EmptyOperator
from airflow.sdk import DAG, TaskGroup


with DAG(
    dag_id="walking_fed_pipeline",
    description="Batch pipeline from source ingestion through serving",
    doc_md="""
    ## Walking Fed pipeline

    This is an orchestration scaffold. Tasks are placeholders and currently
    perform no data operations.

    The monthly schedule matches Falling Fruit and Huwise refreshes. The GHSL
    ingestion task should check for a new release and skip unchanged data.

    Pipeline stages:
    1. Ingest Falling Fruit, Huwise drinking water, and GHSL.
    2. Check raw files, then preserve them in MongoDB or Parquet.
    3. Clean and validate records and load them to PostgreSQL/PostGIS.
    4. Integrate the spatial data, build the DuckDB star schema, and calculate
       survivability scores.
    5. Publish DuckDB views and refresh Neo4j and Redis serving data.
    """,
    start_date=datetime(2024, 1, 1, tzinfo=timezone.utc),
    schedule="@monthly",
    catchup=False,
    max_active_runs=1,
    default_args={
        "owner": "walking-fed",
        "retries": 1,
        "retry_delay": timedelta(minutes=5),
    },
    tags=["walking-fed", "batch", "data-pipeline"],
) as dag:
    start = EmptyOperator(task_id="start")

    with TaskGroup(group_id="ingestion", tooltip="Retrieve source datasets") as ingestion:
        falling_fruit_download = EmptyOperator(
            task_id="falling_fruit_download",
            doc_md="Download the Falling Fruit CSV datasets; use ETags to avoid unchanged downloads.",
        )
        water_download = EmptyOperator(
            task_id="huwise_water_download",
            doc_md="Download the France drinking-water export from Huwise.",
        )
        ghsl_download = EmptyOperator(
            task_id="ghsl_download",
            doc_md="Check for and download a new GHSL population release when available.",
        )

    with TaskGroup(group_id="landing", tooltip="Validate and preserve raw data") as landing:
        check_falling_fruit_files = EmptyOperator(
            task_id="check_falling_fruit_files",
            doc_md="Check that downloaded files are non-empty and row counts are plausible.",
        )
        check_water_file = EmptyOperator(
            task_id="check_water_file",
            doc_md="Check that the water dataset is non-empty and its row count is plausible.",
        )
        check_ghsl_files = EmptyOperator(
            task_id="check_ghsl_files",
            doc_md="Check the GHSL download and expected raster or tabular files.",
        )
        store_falling_fruit_raw = EmptyOperator(
            task_id="store_falling_fruit_in_mongodb",
            doc_md="Preserve raw Falling Fruit records and source metadata in MongoDB.",
        )
        store_water_raw = EmptyOperator(
            task_id="store_water_in_mongodb",
            doc_md="Preserve raw Huwise drinking-water records and source metadata in MongoDB.",
        )
        store_ghsl_raw = EmptyOperator(
            task_id="store_ghsl_as_parquet",
            doc_md="Preserve the GHSL population data in the Parquet landing zone.",
        )

        falling_fruit_download >> check_falling_fruit_files >> store_falling_fruit_raw
        water_download >> check_water_file >> store_water_raw
        ghsl_download >> check_ghsl_files >> store_ghsl_raw

    with TaskGroup(
        group_id="staging",
        tooltip="Clean, validate, and spatially integrate source data",
    ) as staging:
        clean_and_standardize = EmptyOperator(
            task_id="clean_and_standardize",
            doc_md="Normalize names and categories, handle missing values, and exclude unsuitable resources.",
        )
        validate_coordinates_and_ids = EmptyOperator(
            task_id="validate_coordinates_and_resource_ids",
            doc_md="Require valid coordinates and unique source/resource identifiers.",
        )
        load_postgis = EmptyOperator(
            task_id="load_postgis",
            doc_md="Load the cleaned fruit, water, and population data into PostgreSQL/PostGIS.",
        )
        integrate_spatial_data = EmptyOperator(
            task_id="integrate_spatial_data",
            doc_md="Assign resources to tiles and combine tile centroids with GHSL population density.",
        )

        clean_and_standardize >> validate_coordinates_and_ids >> load_postgis
        load_postgis >> integrate_spatial_data

    with TaskGroup(
        group_id="warehouse",
        tooltip="Build analytical tables and survivability scores",
    ) as warehouse:
        build_duckdb_star_schema = EmptyOperator(
            task_id="build_duckdb_star_schema",
            doc_md="Build and refresh the DuckDB dimensions and fruit/water fact tables.",
        )
        calculate_survivability = EmptyOperator(
            task_id="calculate_survivability_scores",
            doc_md="Calculate and persist the survivability score for each tile.",
        )

        build_duckdb_star_schema >> calculate_survivability

    with TaskGroup(
        group_id="serving",
        tooltip="Publish data for product and map queries",
    ) as serving:
        publish_duckdb_views = EmptyOperator(
            task_id="publish_duckdb_views",
            doc_md="Create or refresh views for the business questions and notebook.",
        )
        update_neo4j = EmptyOperator(
            task_id="update_neo4j_neighbors",
            doc_md="Refresh tile-neighbor relationships used to find nearby alternatives.",
        )
        refresh_redis = EmptyOperator(
            task_id="refresh_redis_scores",
            doc_md="Refresh cached tile scores for fast map lookups.",
        )

    finish = EmptyOperator(task_id="finish")

    start >> ingestion
    landing
    staging
    warehouse
    serving

    [
        store_falling_fruit_raw,
        store_water_raw,
        store_ghsl_raw,
    ] >> clean_and_standardize
    integrate_spatial_data >> build_duckdb_star_schema
    calculate_survivability >> [
        publish_duckdb_views,
        update_neo4j,
        refresh_redis,
    ]
    [
        publish_duckdb_views,
        update_neo4j,
        refresh_redis,
    ] >> finish