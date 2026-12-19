"""Snapshot only published identifiers needed to interpret audio keys."""
import json
import re
from concurrent.futures import ThreadPoolExecutor

from archive import digest, stamp


def identifier(value):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise ValueError("invalid identifier")
    return value


def project(entry, doc):
    song = identifier(entry["id"])
    if doc["schema"] != 1 or doc["song"] != song:
        raise ValueError("set mismatch")
    return dict(song=song, layout=entry["set"],
                packs=[dict(hash=identifier(x["hash"]), slots=[identifier(i) for i in x["variants"]])
                       for x in doc["groups"]],
                listen={identifier(k): identifier(v["render_hash"]) for k, v in doc["variants"].items()})


def capture(s3, archive, bucket, day):
    started = stamp()
    raw = s3.get_object(Bucket=bucket, Key="songs.json")["Body"].read()
    songs = json.loads(raw)
    if songs["schema"] != 1 or not re.fullmatch(r"/c/[0-9a-f]+\.json", songs["catalog"]):
        raise ValueError("catalog schema")

    def read(entry):
        if not re.fullmatch(r"/s/" + identifier(entry["id"]) + r"/[0-9a-f]+\.json", entry["set"]):
            raise ValueError("invalid layout key")
        result = s3.get_object(Bucket=bucket, Key=entry["set"][1:])
        return project(entry, json.loads(result["Body"].read()))

    with ThreadPoolExecutor(max_workers=6) as pool:
        rows = list(pool.map(read, songs["songs"]))
    archive.save(f"catalog/{day}", rows, started, catalog=songs["catalog"], index=digest(raw))
