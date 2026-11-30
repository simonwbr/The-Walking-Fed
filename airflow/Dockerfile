FROM apache/airflow:3.4.0-python3.12

COPY --chown=airflow:root airflow/dags/ /opt/airflow/dags/
COPY --chown=airflow:root src/ /opt/airflow/src/

ENV PYTHONPATH=/opt/airflow