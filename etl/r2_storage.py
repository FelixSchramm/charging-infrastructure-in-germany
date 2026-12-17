"""Read and overwrite the pipeline's parquet files in Cloudflare R2.

Every dataset lives under one fixed object key. A new upload replaces the old
object, so nothing accumulates in the bucket (see r2_storage.md). Credentials
come from the environment: R2_ENDPOINT, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY
and R2_BUCKET. The AFIR pipeline on hal uses its own set (AFIR_R2_*) through the
``env_prefix`` argument, so it never touches the GitHub workflows' credentials.
"""

import os
from io import BytesIO

import boto3
import pandas as pd
from botocore.exceptions import ClientError

CHARGING_KEY = "bnetza/combined_ladestation_ladepunkt.parquet"
KBA_KEY = "kba/kba_ev_bestand.parquet"

# A new file must keep at least this share of the previous file's entities.
# Normal fluctuation is a few percent; a broken source drops far more.
MIN_KEEP_RATIO = 0.9


def _client(env_prefix: str = "R2"):
    """Create an S3 client for the R2 endpoint.

    :param env_prefix: prefix of the credential variables (``R2`` reads
        ``R2_ENDPOINT``, ``R2_ACCESS_KEY_ID`` and ``R2_SECRET_ACCESS_KEY``)
    :return: boto3 S3 client
    """
    return boto3.client(
        "s3",
        endpoint_url=os.environ[f"{env_prefix}_ENDPOINT"],
        aws_access_key_id=os.environ[f"{env_prefix}_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ[f"{env_prefix}_SECRET_ACCESS_KEY"],
        region_name="auto",
    )


def read_parquet(key: str, env_prefix: str = "R2") -> pd.DataFrame | None:
    """Download one parquet object from the bucket.

    :param key: object key, e.g. ``CHARGING_KEY``
    :param env_prefix: prefix of the credential variables, see :func:`_client`
    :return: DataFrame, or None if the object does not exist yet
    """
    try:
        obj = _client(env_prefix).get_object(
            Bucket=os.environ[f"{env_prefix}_BUCKET"], Key=key
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return None
        raise
    return pd.read_parquet(BytesIO(obj["Body"].read()))


def list_objects(prefix: str, env_prefix: str = "R2") -> dict:
    """List the objects under a key prefix with their last upload time.

    :param prefix: key prefix, e.g. ``afir/daily/``
    :param env_prefix: prefix of the credential variables, see :func:`_client`
    :return: mapping of object key to its timezone-aware ``LastModified``
    """
    client = _client(env_prefix)
    bucket = os.environ[f"{env_prefix}_BUCKET"]
    objects = {}
    kwargs = {"Bucket": bucket, "Prefix": prefix}
    while True:
        page = client.list_objects_v2(**kwargs)
        for obj in page.get("Contents", []):
            objects[obj["Key"]] = obj["LastModified"]
        if not page.get("IsTruncated"):
            return objects
        kwargs["ContinuationToken"] = page["NextContinuationToken"]


def check_plausible(
    df: pd.DataFrame,
    key: str,
    df_previous: pd.DataFrame | None,
    count_column: str,
    min_keep_ratio: float = MIN_KEEP_RATIO,
) -> None:
    """Refuse new data that is empty or smaller than the current object.

    :param df: new DataFrame
    :param key: object key, only used in the error message
    :param df_previous: current content of the object, or None if it is new
    :param count_column: column whose distinct values are compared, e.g.
        ``ladestation_id``
    :param min_keep_ratio: share of the previous distinct values the new data
        must keep (``1.0`` allows no shrinkage at all)
    :return: None
    :raises ValueError: if the new data is empty or shrank too much
    """
    new_count = df[count_column].nunique()
    if new_count == 0:
        raise ValueError(f"{key}: neue Daten sind leer -- Abbruch, alte Datei bleibt")
    if df_previous is not None:
        previous_count = df_previous[count_column].nunique()
        if new_count < min_keep_ratio * previous_count:
            raise ValueError(
                f"{key}: {new_count} {count_column} neu vs. {previous_count} zuvor "
                f"(unter {min_keep_ratio:.0%}) -- Abbruch, alte Datei bleibt"
            )


def write_parquet(
    df: pd.DataFrame,
    key: str,
    df_previous: pd.DataFrame | None,
    count_column: str,
    datenstand: str | None = None,
    env_prefix: str = "R2",
) -> None:
    """Overwrite one parquet object, but only if the new data is plausible.

    The check runs before the upload, so a broken run never replaces the last
    good file -- there is no older version to fall back to.

    :param df: new DataFrame
    :param key: object key to overwrite
    :param df_previous: current content of the object, or None if it is new
    :param count_column: column whose distinct values are compared, e.g.
        ``ladestation_id``
    :param datenstand: data date as "YYYY-MM-DD", stored as object metadata
        and shown in the dashboard header
    :param env_prefix: prefix of the credential variables, see :func:`_client`
    :return: None
    :raises ValueError: if the new data is empty or shrank too much
    """
    check_plausible(df, key, df_previous, count_column)

    bucket = os.environ[f"{env_prefix}_BUCKET"]
    buffer = BytesIO()
    df.to_parquet(buffer, index=False)
    metadata = {"datenstand": datenstand} if datenstand else {}
    _client(env_prefix).put_object(
        Bucket=bucket,
        Key=key,
        Body=buffer.getvalue(),
        Metadata=metadata,
    )
    print(f"Hochgeladen: r2://{bucket}/{key} ({buffer.tell() / 1e6:.1f} MB)")
