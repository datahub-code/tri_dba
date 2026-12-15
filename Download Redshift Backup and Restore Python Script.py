"""Redshift S3/Windows backup and restore. Edit CONFIG, then run with Python.
Install: py -m pip install boto3 redshift_connector
Redshift COPY cannot read a Windows file: local restore stages files to S3.
"""
import getpass
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

CONFIG = {
    "source": {"host": "SOURCE_ENDPOINT", "port": 5439, "database": "SOURCE_DB", "user": "DB_USER",
               "iam_role": "arn:aws:iam::111111111111:role/RedshiftS3Role"},
    "target": {"host": "TARGET_ENDPOINT", "port": 5439, "database": "TARGET_DB", "user": "DB_USER",
               "iam_role": "arn:aws:iam::222222222222:role/RedshiftS3Role"},
    "s3_bucket": "YOUR_BUCKET", "s3_prefix": "redshift-backups",
    "local_folder": r"C:\RedshiftBackup",
    "aws_profile": None,  # None = normal AWS credential chain
    "s3_region": None,   # Set if bucket is in a different region from Redshift
    "exclude_schemas": [],
    "restore_existing": "skip",  # safest: skip; optionally "truncate" (destructive)
}

LOG = logging.getLogger("redshift")


def qi(s):
    return '"' + s.replace('"', '""') + '"'


def qs(s):
    return "'" + s.replace("'", "''") + "'"


def dbconnect(cfg, password):
    import redshift_connector
    c = redshift_connector.connect(host=cfg["host"], port=cfg["port"], database=cfg["database"],
                                   user=cfg["user"], password=password, ssl=True)
    c.autocommit = True
    return c


def query(c, sql, params=None):
    with c.cursor() as cur:
        cur.execute(sql, params) if params is not None else cur.execute(sql)
        return cur.fetchall() if cur.description else []


def s3client():
    import boto3
    return boto3.Session(profile_name=CONFIG["aws_profile"]).client("s3")


def key(*parts):
    return "/".join(str(p).strip("/") for p in parts if p)


def list_objects(s3, prefix):
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=CONFIG["s3_bucket"], Prefix=prefix)
    for page in pages:
        for obj in page.get("Contents", []):
            yield obj["Key"]


def data_prefix(root, schema, table):
    return key(root, schema, table + "_")


def s3uri(k):
    return "s3://" + CONFIG["s3_bucket"] + "/" + k


def backup(password):
    s3 = s3client()
    cfg = CONFIG["source"]
    run = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    root = key(CONFIG["s3_prefix"], cfg["database"], run)
    local = Path(CONFIG["local_folder"]) / cfg["database"] / run
    c = dbconnect(cfg, password)
    manifest = {"format": "redshift-csv-gzip-v2", "source_database": cfg["database"],
                "created_utc": run, "tables": []}
    failures = 0
    try:
        rows = query(c, "SELECT table_schema, table_name FROM information_schema.tables "
                        "WHERE table_type='BASE TABLE' ORDER BY 1,2")
        tables = [(s, t) for s, t in rows if not s.lower().startswith("pg_")
                  and s.lower() != "information_schema"
                  and s.lower() not in {x.lower() for x in CONFIG["exclude_schemas"]}]
        if not tables:
            raise RuntimeError("No visible user tables. Check database and permissions.")
        LOG.info("Found %d tables", len(tables))
        for s, t in tables:
            name = f"{qi(s)}.{qi(t)}"
            entry = {"schema": s, "table": t, "status": "failed", "rows": None}
            manifest["tables"].append(entry)
            try:
                ddl = str(query(c, f"SHOW TABLE {name}")[0][0])
                entry["ddl"] = ddl
                entry["identity"] = bool(re.search(r"\bIDENTITY\s*\(|\bGENERATED\s+BY\s+DEFAULT\s+AS\s+IDENTITY", ddl, re.I))
                entry["columns"] = [r[0] for r in query(c, "SELECT column_name FROM information_schema.columns "
                                                           "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position", (s, t))]
                entry["rows"] = int(query(c, f"SELECT COUNT(*) FROM {name}")[0][0])
                prefix = data_prefix(root, s, t)
                sql = (f"UNLOAD ({qs('SELECT * FROM ' + name)}) TO {qs(s3uri(prefix))} "
                       f"IAM_ROLE {qs(cfg['iam_role'])} FORMAT AS CSV HEADER GZIP "
                       "PARALLEL OFF ALLOWOVERWRITE")
                query(c, sql)
                files = [k for k in list_objects(s3, prefix) if k.endswith(".gz")]
                if not files and entry["rows"]:
                    raise RuntimeError("UNLOAD returned no data files")
                entry["files"] = [k[len(root) + 1:] for k in files]
                entry["status"] = "ok"
                LOG.info("Backed up %s.%s (%s rows, %s files)", s, t, entry["rows"], len(files))
            except Exception as ex:
                failures += 1
                entry["error"] = str(ex)
                LOG.exception("Backup failed for %s.%s", s, t)
        local.mkdir(parents=True, exist_ok=True)
        (local / "_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        s3.put_object(Bucket=CONFIG["s3_bucket"], Key=key(root, "_manifest.json"),
                      Body=json.dumps(manifest, indent=2).encode())
        for entry in manifest["tables"]:
            if entry["status"] != "ok":
                continue
            for rel in entry["files"]:
                dest = local.joinpath(*rel.split("/"))
                dest.parent.mkdir(parents=True, exist_ok=True)
                s3.download_file(CONFIG["s3_bucket"], key(root, rel), str(dest))
        LOG.info("Backup folder: %s | failed tables: %d", local, failures)
    finally:
        c.close()
    return failures == 0


def restore(password):
    base = Path(CONFIG["local_folder"]) / CONFIG["source"]["database"]
    runs = sorted((p for p in base.iterdir() if (p / "_manifest.json").exists()), reverse=True) if base.exists() else []
    if not runs:
        raise RuntimeError(f"No local backups found under {base}")
    for n, folder in enumerate(runs, 1):
        print(f"{n}. {folder.name}")
    selection = input("Backup number to restore [1 = latest]: ").strip() or "1"
    if not selection.isdigit() or not 1 <= int(selection) <= len(runs):
        raise ValueError("Invalid backup selection")
    folder = runs[int(selection) - 1]
    manifest = json.loads((folder / "_manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format") != "redshift-csv-gzip-v2":
        raise ValueError("Unsupported manifest format")
    good = [e for e in manifest["tables"] if e["status"] == "ok"]
    if len(good) != len(manifest["tables"]):
        raise RuntimeError("Backup has failed tables. Refusing partial restore.")
    print(f"TARGET: {CONFIG['target']['host']} / {CONFIG['target']['database']}")
    print(f"TABLES: {len(good)} | existing-table mode: {CONFIG['restore_existing']}")
    if input("Type RESTORE to proceed: ").strip() != "RESTORE":
        print("Cancelled")
        return False
    s3 = s3client()
    # Redshift COPY does NOT support Windows paths. Upload to S3 first.
    stage = key(CONFIG["s3_prefix"], "restore-staging", folder.name)
    cfg = CONFIG["target"]
    c = dbconnect(cfg, password)
    failures = 0
    try:
        existing = {(s.lower(), t.lower()) for s, t in query(c,
            "SELECT table_schema,table_name FROM information_schema.tables WHERE table_type='BASE TABLE'")}
        for e in good:
            s, t = e["schema"], e["table"]
            name = f"{qi(s)}.{qi(t)}"
            try:
                was_existing = (s.lower(), t.lower()) in existing
                if was_existing:
                    if CONFIG["restore_existing"] == "skip":
                        LOG.warning("Skipping existing table %s", name)
                        continue
                    if CONFIG["restore_existing"] != "truncate":
                        raise ValueError("restore_existing must be skip or truncate")
                else:
                    query(c, f"CREATE SCHEMA IF NOT EXISTS {qi(s)}")
                    # SHOW TABLE output may include additional ALTER OWNER statements.
                    # Only CREATE TABLE is executed, to avoid source-specific ownership.
                    ddl = e["ddl"].strip()
                    if not ddl.upper().startswith("CREATE TABLE"):
                        raise ValueError("Unexpected DDL: requires manual review")
                    ddl = ddl.split(";", 1)[0]  # SHOW TABLE first statement
                    query(c, ddl)
                    existing.add((s.lower(), t.lower()))
                # Stage only the data files for this table; no metadata or stale objects.
                prefix = data_prefix(stage, s, t)
                if any(True for _ in list_objects(s3, prefix)):
                    raise RuntimeError("Restore staging prefix already contains files; use a fresh backup/staging prefix")
                for i, rel in enumerate(e["files"]):
                    src = folder.joinpath(*rel.split("/"))
                    if not src.is_file():
                        raise FileNotFoundError(src)
                    s3.upload_file(str(src), CONFIG["s3_bucket"], prefix + f"{i:06d}.gz")
                if CONFIG["restore_existing"] == "truncate" and was_existing:
                    # Only after the local files have been validated and staged.
                    query(c, f"TRUNCATE TABLE {name}")
                if e["rows"]:
                    sql = (f"COPY {name} FROM {qs(s3uri(prefix))} IAM_ROLE {qs(cfg['iam_role'])} "
                           "FORMAT AS CSV GZIP IGNOREHEADER 1 DATEFORMAT 'auto' TIMEFORMAT 'auto' "
                           + ("EXPLICIT_IDS " if e["identity"] else "")
                           + (f"REGION {qs(CONFIG['s3_region'])}" if CONFIG["s3_region"] else ""))
                    query(c, sql)
                actual = int(query(c, f"SELECT COUNT(*) FROM {name}")[0][0])
                if actual != e["rows"]:
                    raise RuntimeError(f"Count mismatch: expected {e['rows']}, found {actual}")
                LOG.info("Restored %s: %d rows", name, actual)
            except Exception:
                failures += 1
                LOG.exception("Restore failed for %s", name)
        LOG.info("Restore complete. Failed tables: %d", failures)
    finally:
        c.close()
    return failures == 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print("1. Backup source database to S3 and Windows folder")
    print("2. Restore Windows backup to target Redshift via S3")
    choice = input("Choose 1 or 2: ").strip()
    if choice not in {"1", "2"}:
        raise ValueError("Choose 1 or 2")
    environment = "DEV/source" if choice == "1" else "INT/target"
    password = getpass.getpass(f"{environment} Redshift password: ")
    ok = backup(password) if choice == "1" else restore(password)
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
