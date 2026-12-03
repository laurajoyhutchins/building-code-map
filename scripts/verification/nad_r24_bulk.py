"""Public NAD R24 full archive acquisition and streaming state Parquet partition.
No legal, parcel, or mailing-list inference. Exact source ID and lexical fields retained.
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import pathlib
import re
import time
import urllib.request
import zipfile

URL = "https://data.transportation.gov/api/views/fc2s-wawr/files/596a301b-d548-4589-8c63-6b6a8dc34f30?download=true"
CATALOG = "https://data.transportation.gov/api/views/fc2s-wawr.json"
BLOB = "596a301b-d548-4589-8c63-6b6a8dc34f30"
SIZE = 8477543836
ROWS = 99226272
ETAG = 'W/"' + BLOB + '--gzip"'
HEADER = "OID_,AddNum_Pre,Add_Number,AddNum_Suf,AddNo_Full,St_PreMod,St_PreDir,St_PreTyp,St_PreSep,St_Name,St_PosTyp,St_PosDir,St_PosMod,StNam_Full,Building,Floor,Unit,Room,Seat,Addtl_Loc,SubAddress,LandmkName,County,Inc_Muni,Post_City,Census_Plc,Uninc_Comm,Nbrhd_Comm,NatAmArea,NatAmSub,Urbnztn_PR,PlaceOther,PlaceNmTyp,State,Zip_Code,Plus_4,UUID,AddAuth,AddrRefSys,Longitude,Latitude,NatGrid,Elevation,Placement,AddrPoint,Related_ID,RelateType,ParcelSrc,Parcel_ID,AddrClass,Lifecycle,Effective,Expire,DateUpdate,AnomStatus,LocatnDesc,Addr_Type,DeliverTyp,NAD_Source,DataSet_ID".split(",")


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def catalog():
    with urllib.request.urlopen(CATALOG, timeout=60) as r:
        raw = r.read(2_000_000)
    obj = json.loads(raw)
    require(obj["blobId"] == BLOB and obj["blobFileSize"] == SIZE, "publication changed")
    require("September 30, 2026" in obj["description"], "edition changed")
    return raw


def acquire(dest, chunk=128 * 1024**2):
    require(not dest.exists(), "destination exists")
    fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    try:
        os.ftruncate(fd, SIZE)
        def fetch(bounds):
            start, stop = bounds
            expected = f"bytes {start}-{stop-1}/{SIZE}"
            for attempt in range(3):
                try:
                    req = urllib.request.Request(URL, headers={"Range": f"bytes={start}-{stop-1}", "Accept-Encoding": "identity", "User-Agent": "Codebooks public data acquisition"})
                    h = hashlib.sha256()
                    with urllib.request.urlopen(req, timeout=120) as r:
                        require(r.status == 206 and r.headers.get("Content-Range") == expected, "range response mismatch")
                        require(r.headers.get("ETag") == ETAG, "publication ETag changed")
                        pos = start
                        while pos < stop:
                            b = r.read(min(1024**2, stop-pos))
                            require(bool(b), "short body")
                            require(os.pwrite(fd, b, pos) == len(b), "short write")
                            h.update(b)
                            pos += len(b)
                        require(not r.read(1), "overlong body")
                    print(f"Verified bytes {start}-{stop-1}", flush=True)
                    return {"start": start, "stop_exclusive": stop, "sha256": h.hexdigest()}
                except (OSError, ValueError):
                    if attempt == 2:
                        raise
                    time.sleep(2**attempt)
        bounds = [(start,min(start+chunk,SIZE)) for start in range(0,SIZE,chunk)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            pins=list(pool.map(fetch,bounds))
        os.fsync(fd)
    finally:
        os.close(fd)
    return pins


def partition(archive, output, expected_rows):
    import numpy as np
    import pyarrow as pa
    import pyarrow.csv as csv
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    output.mkdir()
    seen = np.zeros(expected_rows+1, dtype=np.bool_)
    counts = {}
    state_paths = {}
    writers = {}
    all_rows = 0
    with zipfile.ZipFile(archive) as z:
        members = [i for i in z.infolist() if not i.is_dir()]
        require(len(members) == 1 and members[0].filename.endswith("NAD_r24.txt"), "unexpected ZIP member")
        member = members[0]
        try:
            with z.open(member) as stream:
                reader = csv.open_csv(stream, read_options=csv.ReadOptions(block_size=32*1024**2, use_threads=True, encoding="utf8"), parse_options=csv.ParseOptions(delimiter=",", newlines_in_values=True), convert_options=csv.ConvertOptions(column_types={name:pa.string() for name in HEADER}, strings_can_be_null=False, null_values=[]))
                require(reader.schema.names == HEADER, "header mismatch")
                for batch in reader:
                    require(batch.schema.names == HEADER and all(c.null_count==0 for c in batch.columns), "unexpected null or field mismatch")
                    ids = pc.cast(batch.column(0), pa.int64()).to_numpy()
                    require(len(ids)>0 and ids.min()>=1 and ids.max()<=expected_rows, "source ID out of expected range")
                    require(len(np.unique(ids))==len(ids) and not seen[ids].any(), "duplicate OID")
                    seen[ids]=True
                    states = batch.column(33)
                    for state in pc.unique(states).to_pylist():
                        key=state if re.fullmatch(r"[A-Z]{2}",state) else "other-"+hashlib.sha256(state.encode()).hexdigest()[:16]
                        require(key not in state_paths or state_paths[key]==state, "state name collision")
                        state_paths[key]=state
                        table=pa.Table.from_batches([batch]).filter(pc.equal(states,state))
                        if key not in writers:
                            writers[key]=pq.ParquetWriter(output/(key+".parquet"), table.schema, compression="zstd", compression_level=3, use_dictionary=True)
                        writers[key].write_table(table,row_group_size=128000)
                        counts[key]=counts.get(key,0)+table.num_rows
                    all_rows+=batch.num_rows
                    if all_rows//5_000_000 != (all_rows-batch.num_rows)//5_000_000:
                        print(f"Parsed {all_rows} rows",flush=True)
        finally:
            for writer in writers.values():
                writer.close()
        # zipfile checks member CRC on complete consumption; explicit row census.
        require(all_rows==expected_rows and int(seen.sum())==expected_rows, "incomplete OID census")
    partitions=[]
    for key,count in sorted(counts.items()):
        p=output/(key+".parquet")
        meta=pq.ParquetFile(p).metadata
        require(meta.num_rows==count and meta.num_columns==len(HEADER), "partition readback mismatch")
        partitions.append({"state":state_paths[key],"file":p.name,"rows":count,"bytes":p.stat().st_size,"sha256":digest(p)})
    require(sum(p["rows"] for p in partitions)==expected_rows, "partition row count mismatch")
    return {"rows":all_rows,"unique_oid_census":int(seen.sum()),"columns":HEADER,"member":member.filename,"member_bytes":member.file_size,"member_crc32":f"{member.CRC:08x}","partitions":partitions,"pyarrow":pa.__version__,"numpy":np.__version__}


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--out",type=pathlib.Path,required=True)
    a=p.parse_args()
    a.out.mkdir()
    t=time.monotonic()
    (a.out/"catalog-before.json").write_bytes(catalog())
    raw=a.out/"TXT.zip"
    ranges=acquire(raw)
    sha=digest(raw)
    print("Archive SHA256",sha,flush=True)
    result=partition(raw,a.out/"partitions",ROWS)
    (a.out/"catalog-after.json").write_bytes(catalog())
    receipt={"edition":"2026-09-30","blob":BLOB,"source_url":URL,"archive_bytes":raw.stat().st_size,"archive_sha256":sha,"ranges":ranges,"build":result,"seconds":time.monotonic()-t,"limits":["No legal authority, completeness of real-world addresses, or public redistribution determination. Parquet partitions preserve all 60 parsed text fields; original ZIP reproducible from exact source pin, not retained in artifact."]}
    (a.out/"receipt.json").write_text(json.dumps(receipt,indent=2)+"\n")
    raw.unlink()
    print(json.dumps({k:v for k,v in receipt.items() if k!="ranges"},indent=2),flush=True)


if __name__=="__main__":
    main()
