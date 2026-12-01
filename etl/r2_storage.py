"""Read and overwrite the pipeline's parquet files in Cloudflare R2.

Every dataset lives under one fixed object key. A new upload replaces the old
object, so nothing accumulates in the bucket (see r2_storage.md). Credentials
come from the environment: R2_ENDPOINT, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY
and R2_BUCKET.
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


def _client():
    """Create an S3 client for the R2 endpoint.

    :return: boto3 S3 client
    """
    return boto3.client(
        "s3",
        endpoint_url=os.environ["R2_ENDPOINT"],
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
    )


def read_parquet(key: str) -> pd.DataFrame | None:
    """Download one parquet object from the bucket.

    :param key: object key, e.g. ``CHARGING_KEY``
    :return: DataFrame, or None if the object does not exist yet
    """
    try:
        obj = _client().get_object(Bucket=os.environ["R2_BUCKET"], Key=key)
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return None
        raise
    return pd.read_parquet(BytesIO(obj["Body"].read()))


def write_parquet(
    df: pd.DataFrame,
    key: str,
    df_previous: pd.DataFrame | None,
    count_column: str,
    datenstand: str | None = None,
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
    :return: None
    :raises ValueError: if the new data is empty or shrank too much
    """
    new_count = df[count_column].nunique()
    if new_count == 0:
        raise ValueError(f"{key}: neue Daten sind leer -- Abbruch, alte Datei bleibt")
    if df_previous is not None:
        previous_count = df_previous[count_column].nunique()
        if new_count < MIN_KEEP_RATIO * previous_count:
            raise ValueError(
                f"{key}: {new_count} {count_column} neu vs. {previous_count} zuvor "
                f"(unter {MIN_KEEP_RATIO:.0%}) -- Abbruch, alte Datei bleibt"
            )

    buffer = BytesIO()
    df.to_parquet(buffer, index=False)
    metadata = {"datenstand": datenstand} if datenstand else {}
    _client().put_object(
        Bucket=os.environ["R2_BUCKET"],
        Key=key,
        Body=buffer.getvalue(),
        Metadata=metadata,
    )
    print(
        f"Hochgeladen: r2://{os.environ['R2_BUCKET']}/{key} ({buffer.tell() / 1e6:.1f} MB)"
    )
