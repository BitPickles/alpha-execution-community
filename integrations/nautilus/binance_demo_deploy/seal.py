"""Root-sealed public Demo acceptance source and SDK. No credential reads."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path,PurePosixPath
import re
import stat
import subprocess
import sys

BASE=Path('/Library/AlphaExecutionCommunity/binance-spot')
RELEASE_ID='4b1699c271437765bbf08ab518d9f5711f162dd5c8b26e782d3de197d5498c74'
SDK_VERSION='1.231.0+alpha.phase4.2'
RELEASE=BASE/'releases'/RELEASE_ID
RUNTIME=RELEASE/'runtime/bin/python3'
NAMESPACE=BASE/'tools/binance-demo-acceptance'
ENV={'PATH':'/usr/bin:/bin:/usr/sbin:/sbin','HOME':'/var/empty','LC_ALL':'C','TZ':'UTC',
     'PYTHONDONTWRITEBYTECODE':'1'}
LIMIT=1024*1024
BOOTSTRAP=frozenset({'seal.py','controller.py','worker.py','authority.py','capability.py',
                    'credentials.py','relay.py','receipt.py','public_receipts.py','probe.py','sdk_install.py','SCOPE.md','SOURCE_FREEZE.json'})


class DeploymentBlocked(RuntimeError):pass


def need(value,code='OFFLINE_ADDON_CHECK_FAILED'):
    if not value:raise DeploymentBlocked(code)


def digest(raw):return hashlib.sha256(raw).hexdigest()


def _has_only_primary_group(gid):
    if sys.platform != 'darwin':
        return os.getgroups() == [gid]

    # On macOS, Python calls the extended directory-service group lookup.
    # The unadorned kernel symbol reads this process's actual credentials.
    import ctypes
    group = ctypes.c_uint32()
    try:
        kernel = ctypes.CDLL('/usr/lib/system/libsystem_kernel.dylib')
        getgroups = kernel.getgroups
        getgroups.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint32)]
        getgroups.restype = ctypes.c_int
        return getgroups(1, ctypes.byref(group)) == 1 and group.value == gid
    except (AttributeError, OSError):
        return False


def process_identity_matches(uid, gid):
    return (uid > 0 and gid > 0
            and os.getuid() == os.geteuid() == uid
            and os.getgid() == os.getegid() == gid
            and _has_only_primary_group(gid))


def relative(name):
    need(type(name) is str and name and '\\' not in name and ':' not in name,'UNSAFE_PUBLIC_PATH')
    p=PurePosixPath(name)
    need(not p.is_absolute() and str(p)==name and all(x not in {'','..','.'} for x in p.parts),'UNSAFE_PUBLIC_PATH')
    need(all(re.fullmatch(r'[A-Za-z0-9_+.-]+',x) for x in p.parts),'UNSAFE_PUBLIC_PATH')
    return p.parts


def pairs(items):
    result={}
    for k,v in items:need(k not in result,'DUPLICATE_MANIFEST_FIELD');result[k]=v
    return result


def parse_manifest(raw,expected):
    need(type(expected) is str and re.fullmatch('[a-f0-9]{64}',expected)
         and type(raw) is bytes and len(raw)<=LIMIT and digest(raw)==expected,'MANIFEST_DIGEST_MISMATCH')
    try:d=json.loads(raw,object_pairs_hook=pairs)
    except DeploymentBlocked:raise
    except Exception:raise DeploymentBlocked('INVALID_PUBLIC_MANIFEST') from None
    need(type(d) is dict and set(d)=={'schema','kind','release_id','source_freeze_sha256','files',
        'production_enabled','network_enabled','allow_orders','connector_permissions'},'INVALID_PUBLIC_MANIFEST')
    need(d['schema']==1 and type(d['schema']) is int and d['kind']=='BINANCE_SPOT_DEMO_ACCEPTANCE_V1'
         and d['release_id']==RELEASE_ID and type(d['source_freeze_sha256']) is str
         and re.fullmatch('[a-f0-9]{64}',d['source_freeze_sha256'])
         and d['production_enabled'] is False and d['network_enabled'] is False and d['allow_orders'] is False
         and d['connector_permissions']=={},'INVALID_OFFLINE_POLICY')
    need(type(d['files']) is dict and 5<=len(d['files'])<=200,'INVALID_FILE_INVENTORY')
    need(BOOTSTRAP<=set(d['files']) and 'payload/lib/attribution.py' in d['files'],'INCOMPLETE_ADDON')
    need(d['files']['SOURCE_FREEZE.json']==d['source_freeze_sha256'],'SOURCE_FREEZE_BINDING_MISMATCH')
    for n,h in d['files'].items():
        relative(n);need(type(h) is str and re.fullmatch('[a-f0-9]{64}',h),'INVALID_FILE_HASH')
        need(n in BOOTSTRAP or n=='payload/integrations/nautilus/binance_demo_dns/policy.json' or (n.endswith('.py') and
             (n.startswith(('payload/lib/','payload/integrations/nautilus/'))
              or n=='payload/integrations/__init__.py')),'NONPUBLIC_PAYLOAD_FORBIDDEN')
    return d


def clear_acl(paths):
    # Root namespace paths are already fd-walked/root-owned before this call.
    for start in range(0,len(paths),80):
        r=subprocess.run(['/bin/ls','-lde',*[str(p) for p in paths[start:start+80]]],env=ENV,
            stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=20)
        need(r.returncode==0 and not any(re.match(rb'^\s*\d+:',x) for x in r.stdout.splitlines()),'EXTENDED_ACL_FORBIDDEN')


def directory(path,*,owners=(0,),mode=None):
    """Anchor every component with O_NOFOLLOW; never trust a resolved string."""
    path=Path(path);need(path.is_absolute(),'ABSOLUTE_PUBLIC_PATH_REQUIRED')
    fd=os.open('/',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        s=os.fstat(fd);need(s.st_uid in owners and not s.st_mode&0o022,'UNTRUSTED_DIRECTORY')
        for part in path.parts[1:]:
            new=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            os.close(fd);fd=new;s=os.fstat(fd)
            need(stat.S_ISDIR(s.st_mode) and s.st_uid in owners and not s.st_mode&0o022,'UNTRUSTED_DIRECTORY')
        if mode is not None:need(stat.S_IMODE(os.fstat(fd).st_mode)==mode,'INVALID_DIRECTORY_MODE')
        return fd
    except BaseException:os.close(fd);raise


def read_at(parent,name,*,owners=(0,),mode=None,maximum=LIMIT):
    fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
    try:
        s=os.fstat(fd)
        need(stat.S_ISREG(s.st_mode) and s.st_uid in owners and s.st_nlink==1
             and not s.st_mode&0o022 and s.st_size<=maximum,'UNTRUSTED_PUBLIC_FILE')
        if mode is not None:need(stat.S_IMODE(s.st_mode)==mode,'INVALID_FILE_MODE')
        with os.fdopen(fd,'rb',closefd=False) as source:raw=source.read(maximum+1)
        need(len(raw)<=maximum,'PUBLIC_FILE_SIZE_LIMIT');return raw
    finally:os.close(fd)


def _child_dir(parent,parts,*,owners=(0,),mode=None):
    fd=os.dup(parent)
    try:
        for part in parts:
            new=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            os.close(fd);fd=new;s=os.fstat(fd)
            need(s.st_uid in owners and not s.st_mode&0o022,'UNTRUSTED_PAYLOAD_DIRECTORY')
            if mode is not None:need(stat.S_IMODE(s.st_mode)==mode,'INVALID_DIRECTORY_MODE')
        return fd
    except BaseException:os.close(fd);raise


def read_bundle(path,expected,*,protected,check_acl=True):
    owners=(0,) if protected else (0,501)
    root=directory(path,owners=owners,mode=0o555 if protected else None)
    try:
        raw=read_at(root,'MANIFEST.json',owners=owners,mode=0o444 if protected else None)
        manifest=parse_manifest(raw,expected);files={}
        allowed_dirs={''}
        for name in manifest['files']:
            parts=relative(name)
            allowed_dirs.update('/'.join(parts[:i]) for i in range(1,len(parts)))
            parent=_child_dir(root,parts[:-1],owners=owners,mode=0o555 if protected else None)
            try:content=read_at(parent,parts[-1],owners=owners,mode=0o444 if protected else None)
            finally:os.close(parent)
            need(digest(content)==manifest['files'][name],'PAYLOAD_DIGEST_MISMATCH');files[name]=content
        freeze=json.loads(files['SOURCE_FREEZE.json'],object_pairs_hook=pairs)
        need(type(freeze) is dict and set(freeze)=={'schema','kind','files'} and type(freeze['schema']) is int
            and freeze['schema']==1 and freeze['kind']=='BINANCE_DEMO_ACCEPTANCE_SOURCE_FREEZE_V1'
            and type(freeze['files']) is dict,'SOURCE_FREEZE_DOCUMENT_INVALID')
        for name,checksum in freeze['files'].items():
            relative(name);need(type(checksum) is str and manifest['files'].get('payload/'+name)==checksum,
                                'FROZEN_SOURCE_PAYLOAD_MISMATCH')
        def inventory(fd,prefix=''):
            for name in os.listdir(fd):
                s=os.stat(name,dir_fd=fd,follow_symlinks=False);rel=prefix+name
                if stat.S_ISDIR(s.st_mode):
                    need(rel in allowed_dirs,'EXTRA_DIRECTORY')
                    child=_child_dir(fd,(name,),owners=owners,mode=0o555 if protected else None)
                    try:inventory(child,rel+'/')
                    finally:os.close(child)
                else:need(rel in manifest['files'] or rel=='MANIFEST.json','EXTRA_PUBLIC_FILE')
        inventory(root)
        if protected and check_acl:
            all_paths=[Path(path),*Path(path).parents,*[Path(path)/n for n in files],
                       *[Path(path)/n for n in allowed_dirs if n],Path(path)/'MANIFEST.json']
            clear_acl(all_paths)
        return raw,manifest,files
    finally:os.close(root)


def install(source,expected):
    """Read/hash ALL untrusted public bytes before root namespace mutations."""
    raw,manifest,files=read_bundle(source,expected,protected=False)
    tools=directory(BASE/'tools')
    try:
        clear_acl([BASE/'tools',*(BASE/'tools').parents])
        created=False
        try:os.mkdir('binance-demo-acceptance',0o700,dir_fd=tools);created=True
        except FileExistsError:pass
        namespace=_child_dir(tools,('binance-demo-acceptance',))
        try:
            if created:os.fchown(namespace,0,0);os.fchmod(namespace,0o755)
            need(stat.S_IMODE(os.fstat(namespace).st_mode) in {0o755,0o555},'INVALID_NAMESPACE_MODE')
            clear_acl([NAMESPACE])
            try:os.mkdir(expected,0o700,dir_fd=namespace)
            except FileExistsError:
                read_bundle(NAMESPACE/expected,expected,protected=True);return NAMESPACE/expected
            package=_child_dir(namespace,(expected,));opened={'':package}
            try:
                for name,content in {**files,'MANIFEST.json':raw}.items():
                    parts=relative(name);prefix='';parent=package
                    for component in parts[:-1]:
                        prefix=prefix+'/'+component if prefix else component
                        if prefix not in opened:
                            os.mkdir(component,0o700,dir_fd=parent)
                            opened[prefix]=_child_dir(parent,(component,))
                        parent=opened[prefix]
                    fd=os.open(parts[-1],os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o400,dir_fd=parent)
                    try:
                        with os.fdopen(fd,'wb',closefd=False) as f:f.write(content);f.flush();os.fsync(fd)
                        os.fchown(fd,0,0);os.fchmod(fd,0o444)
                    finally:os.close(fd)
                for name in sorted(opened,key=lambda p:p.count('/')+bool(p),reverse=True):
                    os.fchown(opened[name],0,0);os.fchmod(opened[name],0o555);os.fsync(opened[name])
            finally:
                for fd in opened.values():os.close(fd)
        finally:os.close(namespace)
    finally:os.close(tools)
    # A partial directory is never deleted, repaired or overwritten on retry.
    read_bundle(NAMESPACE/expected,expected,protected=True)
    return NAMESPACE/expected


def verify_release(*,check_acl=True):
    """Validate the existing public SDK closure before executing its build checker."""
    root=directory(RELEASE,mode=0o555)
    try:
        raw=read_at(root,'MANIFEST.json',mode=0o444,maximum=16*LIMIT)
        need(digest(raw)==RELEASE_ID,'EXISTING_RELEASE_DIGEST_MISMATCH')
        doc=json.loads(raw,object_pairs_hook=pairs)
        need(doc['schema']==1 and doc['environment']=='DEMO' and doc['production_enabled'] is False
             and doc['version']==SDK_VERSION and type(doc['files']) is dict
             and type(doc['directories']) is list,'EXISTING_RELEASE_POLICY_MISMATCH')
        declared_dirs=set()
        for name in doc['directories']:
            if name in {'','.'}:continue
            relative(name);declared_dirs.add(name)
        for name,item in doc['files'].items():
            parts=relative(name)
            need(type(item) is dict and set(item)=={'sha256','executable'}
                 and type(item['executable']) is bool and re.fullmatch('[a-f0-9]{64}',item['sha256']),
                 'EXISTING_RELEASE_INVENTORY_INVALID')
            parent=_child_dir(root,parts[:-1],mode=0o555)
            try:fd=os.open(parts[-1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
            finally:os.close(parent)
            try:
                s=os.fstat(fd)
                need(stat.S_ISREG(s.st_mode) and s.st_uid==0 and s.st_gid==0 and s.st_nlink==1
                     and stat.S_IMODE(s.st_mode)==(0o555 if item['executable'] else 0o444),
                     'EXISTING_RELEASE_FILE_METADATA_INVALID')
                h=hashlib.sha256()
                with os.fdopen(fd,'rb',closefd=False) as f:
                    for block in iter(lambda:f.read(128*1024),b''):h.update(block)
                need(h.hexdigest()==item['sha256'],'EXISTING_RELEASE_FILE_DIGEST_MISMATCH')
            finally:os.close(fd)
        def walk(fd,prefix=''):
            for name in os.listdir(fd):
                info=os.stat(name,dir_fd=fd,follow_symlinks=False);path=prefix+name
                if stat.S_ISDIR(info.st_mode):
                    need(path in declared_dirs,'EXISTING_RELEASE_EXTRA_DIRECTORY')
                    child=_child_dir(fd,(name,),mode=0o555)
                    try:walk(child,path+'/')
                    finally:os.close(child)
                else:need(path in doc['files'] or path=='MANIFEST.json','EXISTING_RELEASE_EXTRA_FILE')
        walk(root)
        paths=[RELEASE,*RELEASE.parents,RELEASE/'MANIFEST.json',
               *[RELEASE/n for n in declared_dirs],*[RELEASE/n for n in doc['files']]]
        if check_acl:clear_acl(paths)
        return {'release_id':RELEASE_ID,'files_verified':len(doc['files']),
                'directories_verified':len(declared_dirs)}
    finally:os.close(root)
