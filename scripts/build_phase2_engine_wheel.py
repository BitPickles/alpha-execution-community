#!/usr/bin/env python3
"""Reproducible metadata-only local build: upgrade the pinned vulnerable fsspec.

All engine/native package bytes remain official. This does NOT incorporate the
separate OKX Rust attribution source patch; that compiled connector stays off.
"""
import argparse
import base64
import csv
import hashlib
import io
import json
from pathlib import Path
import zipfile

UPSTREAM_SHA256='0697f51e9143f9d8d040f75d2e6a45218003cc34f7ea5b0eb2f9cda6935427de'
LOCAL_VERSION='1.231.0+alpha.phase2.1'
FILENAME=f'nautilus_trader-{LOCAL_VERSION}-cp312-cp312-win_amd64.whl'


def build(source: Path, destination: Path):
    if hashlib.sha256(source.read_bytes()).hexdigest()!=UPSTREAM_SHA256:
        raise ValueError('upstream_wheel_fingerprint_mismatch')
    destination.mkdir(parents=True,exist_ok=True)
    output=destination/FILENAME
    old='nautilus_trader-1.231.0.dist-info/'
    new=f'nautilus_trader-{LOCAL_VERSION}.dist-info/'
    content={};changes=[];native_unchanged=0
    with zipfile.ZipFile(source) as archive:
        for entry in archive.infolist():
            if entry.is_dir() or entry.filename==old+'RECORD':continue
            name=entry.filename.replace(old,new,1)
            data=archive.read(entry.filename)
            if entry.filename==old+'METADATA':
                text=data.decode('utf-8')
                original='Requires-Dist: fsspec (==2026.2.0)'
                if text.count(original)!=1 or text.count('Version: 1.231.0\n')!=1:
                    raise ValueError('unrecognized_upstream_metadata')
                data=text.replace('Version: 1.231.0\n',f'Version: {LOCAL_VERSION}\n',1).replace(
                    original,'Requires-Dist: fsspec (==2026.6.0)',1).encode('utf-8')
                changes.append(dict(file='METADATA',old='fsspec==2026.2.0',new='fsspec==2026.6.0'))
            if name.startswith('nautilus_trader/'):
                native_unchanged+=1
            content[name]=data
    records=[]
    for name,data in sorted(content.items()):
        digest=base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()
        records.append((name,'sha256='+digest,str(len(data))))
    records.append((new+'RECORD','',''))
    stream=io.StringIO(newline='');csv.writer(stream,lineterminator='\n').writerows(records)
    content[new+'RECORD']=stream.getvalue().encode()
    with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED,compresslevel=6) as archive:
        for name,data in sorted(content.items()):
            info=zipfile.ZipInfo(name,date_time=(2026,11,5,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
            info.external_attr=0o100644<<16
            archive.writestr(info,data,compress_type=zipfile.ZIP_DEFLATED,compresslevel=6)
    manifest=dict(upstream_version='1.231.0',distribution_version=LOCAL_VERSION,
        upstream_sha256=UPSTREAM_SHA256,patched_wheel_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
        filename=FILENAME,changes=changes,engine_package_files_byte_unchanged=native_unchanged,
        broker_rust_patch_included=False,official_private_connectors_enabled=False,
        vulnerability='GHSA-27vj-qcqg-25rc',build_script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    return manifest


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--source',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True);p.add_argument('--manifest',type=Path,required=True)
    a=p.parse_args();result=build(a.source,a.output);a.manifest.parent.mkdir(parents=True,exist_ok=True)
    a.manifest.write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8');print(json.dumps(result,indent=2))
