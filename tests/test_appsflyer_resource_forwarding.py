"""Synthetic resources and DEX; no SDK tools, network, or device required."""
import struct
import zipfile
from urllib.parse import parse_qs, urlparse

import pytest

from af_key_validation import sanitize_detector_key, apply_verified_key, usable_af_key
from apk_string_resources import string_resources, ResourceError
from appsflyer_dex import recover_init_keys
from tests.test_appsflyer_dex import uleb

KEY = 'InventedForwardedDeveloperKey'
RID = 0x7f010000


def pool(strings, utf8=True):
    data = bytearray(); offsets = []
    for s in strings:
        offsets.append(len(data))
        raw = s.encode('utf-8' if utf8 else 'utf-16le')
        data += (bytes([len(s), len(raw)]) + raw + b'\0' if utf8 else
                 struct.pack('<H', len(raw)//2) + raw + b'\0\0')
    return (struct.pack('<HHIIIIII', 1, 28, 28+4*len(strings)+len(data),
                        len(strings), 0, 0x100 if utf8 else 0, 28+4*len(strings), 0)
            + struct.pack('<'+'I'*len(offsets), *offsets) + data)


def resources(values=(KEY,), *, utf8=True, reference=False, offset_flags=0):
    global_pool = pool(list(values), utf8)
    type_pool = pool(['string']); key_pool = pool(['some_obfuscated_name'])
    chunks = []
    for i, value in enumerate(values):
        offsets = struct.pack('<H' if offset_flags == 2 else '<I', 0)
        config = struct.pack('<I', 4)
        header = struct.pack('<HHIBBHII', 0x201, 24, 24+len(offsets)+16,
                             1, offset_flags, 0, 1, 24+len(offsets)) + config
        entry = struct.pack('<HHI', 8, 0, 0) + struct.pack('<HBBI', 8, 0, 1 if reference else 3, i)
        chunks.append(header+offsets+entry)
    size = 288+len(type_pool)+len(key_pool)+sum(map(len, chunks))
    package = bytearray(288)
    struct.pack_into('<HHII', package, 0, 0x200, 288, size, 0x7f)
    struct.pack_into('<I', package, 268, 288)
    struct.pack_into('<I', package, 276, 288+len(type_pool))
    package += type_pool+key_pool+b''.join(chunks)
    return struct.pack('<HHII', 2, 12, 12+len(global_pool)+len(package), 1)+global_pool+package


def forwarding_dex(*, overwrite=False, conflicting_override=False, agreeing_override=False,
                   native_override=False, unrelated_sdk=False, literal=False,
                   no_init=False, wide=False, resource_id=RID):
    types = ['Ltest/Startup;', 'Ltest/Impl;', 'Ltest/Bridge;',
             'Ltest/OtherSDK;' if unrelated_sdk else 'Lcom/appsflyer/AppsFlyerLib;',
             'Landroid/content/Context;', 'Ljava/lang/String;', 'V', 'I',
             'Ljava/lang/Object;', 'Ltest/OtherImpl;', 'J']
    # Signature identity, rather than any wrapper/package/resource name, proves use.
    bridge_args = (4, 10, 5) if wide else (4, 5)
    protos = [((), 6), (bridge_args, 6), ((5, 4), 3), ((7,), 5)]
    methods = [(0, 0, 'run'), (1, 1, 'q'), (2, 1, 'q'), (3, 2, 'init'),
               (4, 3, 'getString'), (9, 1, 'q')]
    strings = list(types)+['run', 'q', 'init', 'getString', KEY]
    data = bytearray(112)
    def reserve(n):o=len(data);data.extend(bytes(n));return o
    def add(raw):o=len(data);data.extend(raw);return o
    def put(o,*v):struct.pack_into('<'+'I'*len(v),data,o,*v)
    def align():
        while len(data)%4:data.append(0)
    so=reserve(4*len(strings));to=reserve(4*len(types));po=reserve(12*len(protos))
    extra = conflicting_override or agreeing_override or native_override
    mo=reserve(8*len(methods));co=reserve(32*(4 if extra else 3))
    for i,s in enumerate(strings):put(so+4*i,add(uleb(len(s))+s.encode()+b'\0'))
    for i,t in enumerate(types):put(to+4*i,strings.index(t))
    for i,(args,ret) in enumerate(protos):
        align();at=add(struct.pack('<I'+'H'*len(args),len(args),*args)) if args else 0
        put(po+12*i,0,ret,at)
    for i,(owner,proto,name) in enumerate(methods):
        struct.pack_into('<HHI',data,mo+8*i,owner,proto,strings.index(name))
    # caller: const resource id; Context.getString; move result; invoke bridge.
    caller = ([0x021a, strings.index(KEY)] if literal else
              [0x0014,resource_id&0xffff,resource_id>>16,0x206e,4,0x0001,0x020c])
    # wide case: receiver v0, Context v1, long v2/v3, key v4.
    if wide:
        caller = [0x0014,RID&0xffff,RID>>16,0x206e,4,0x0001,0x040c,
                  0x5472,2,0x3210,0x0e]
        key_reg=6; context_reg=3; ins=5; registers=7
    else:
        caller += [0x3072,2,0x0213,0x0e]
        key_reg=4; context_reg=3; ins=3; registers=5
    wrapper = []
    if overwrite:
        # One predecessor loses the incoming key; neither summary nor caller
        # may promote a constant across this join.
        wrapper += [0x0038,4,(key_reg<<8)|0x12,0]
    if not no_init:wrapper += [0x306e,3,(context_reg<<8)|(key_reg<<4)]
    wrapper += [0x0e]
    bodies=[(0,caller,8,0,8),(1,wrapper,registers,ins,1),(2,None,0,0,0x401)]
    if conflicting_override:bodies.append((5,[0x0412,0x306e,3,0x0340,0x0e],5,3,1))
    if agreeing_override:bodies.append((5,list(wrapper),registers,ins,1))
    if native_override:bodies.append((5,None,0,0,0x101))
    for class_i,(mi,code,n,incoming,access) in enumerate(bodies):
        code_at=0
        if code is not None:
            align();code_at=add(struct.pack('<HHHHII',n,incoming,5,0,0,len(code))
                                +struct.pack('<'+'H'*len(code),*code))
        class_at=add(b'\0\0\1\0'+uleb(mi)+uleb(access)+uleb(code_at))
        interfaces=0
        if mi in (1,5):align();interfaces=add(struct.pack('<IH',1,2))
        put(co+32*class_i, methods[mi][0], 0x601 if mi==2 else 1,
            1 if mi==5 and native_override else 8, interfaces, 0xffffffff,0,class_at,0)
    data[:8]=b'dex\n035\0';put(32,len(data),112,0x12345678)
    for o,c,t in [(56,len(strings),so),(64,len(types),to),(72,len(protos),po),
                  (88,len(methods),mo),(96,len(bodies),co)]:put(o,c,t)
    return bytes(data)


def make_apk(tmp_path, *, arsc=None, **dex_options):
    p=tmp_path/'sample.apk'
    with zipfile.ZipFile(p,'w') as z:
        z.writestr('classes.dex',forwarding_dex(**dex_options))
        z.writestr('resources.arsc',resources() if arsc is None else arsc)
    return p


@pytest.mark.parametrize('utf8,offset_flags', [(True,0),(False,0),(True,1),(True,2)])
def test_resource_formats_have_same_unambiguous_value(utf8,offset_flags):
    assert string_resources(resources(utf8=utf8,offset_flags=offset_flags))=={RID:KEY}


def test_conflicting_locales_references_and_malformed_tables_fail_closed():
    assert string_resources(resources((KEY,'OtherDeveloperKey')))=={}
    assert string_resources(resources(reference=True))=={}
    for raw in (b'', resources()[:-1]):
        with pytest.raises(ResourceError):string_resources(raw)
    with pytest.raises(ResourceError):string_resources(resources(),deadline=-1)


@pytest.mark.parametrize('options', [{},{'wide':True},{'literal':True},{'agreeing_override':True}])
def test_resource_or_literal_through_proven_interface_wrapper_reaches_backend(tmp_path, options):
    from adb_pusher import build_backend_url
    from automation_adaptation import build_backend_submission_payload
    facts=recover_init_keys(make_apk(tmp_path,**options))
    assert {f['value'] for f in facts}=={KEY}
    f=apply_verified_key(sanitize_detector_key({'af_key':KEY,'SDK列表':[]}),facts)
    assert usable_af_key(f)==KEY and f['_af_key_status']=='verified'
    assert build_backend_submission_payload(f,'test.app')['af_key']==KEY
    params=parse_qs(urlparse(build_backend_url(f,'test.app')).fragment.split('?',1)[1])
    assert params['af_key']==[KEY]


@pytest.mark.parametrize('options', [
    {'overwrite':True}, {'conflicting_override':True}, {'native_override':True}, {'unrelated_sdk':True},
    {'no_init':True}, {'arsc':resources((KEY,'ConflictingLocaleKey'))},
    {'arsc':resources(('currentLangCode',))}, {'arsc':resources(reference=True)},
    {'arsc':b'malformed table'}, {'resource_id':RID+1},
])
def test_unproven_forwarding_or_resource_never_grants_a_key(tmp_path,options):
    assert not recover_init_keys(make_apk(tmp_path,**options))


def test_supplement_promotes_proven_key_and_both_backend_paths_receive_it(tmp_path):
    from pathlib import Path
    from subprocess import CompletedProcess
    from tests.test_appsflyer_supplement import run_for, PKG, UID
    from appsflyer_supplement import supplement_af_key
    from adb_pusher import build_backend_url
    from automation_adaptation import build_backend_submission_payload
    sample=make_apk(tmp_path).read_bytes(); base,calls=run_for()
    def runner(cmd,**kwargs):
        if 'stat' in cmd:
            return CompletedProcess(cmd,0,str(len(sample)),'')
        if 'pull' in cmd:
            Path(cmd[-1]).write_bytes(sample)
            return CompletedProcess(cmd,0,'','')
        return base(cmd,**kwargs)
    source=sanitize_detector_key({'ok':True,'af_key':KEY,'归因平台':'AppsFlyer',
                                  'SDK列表':[{'名称':'Appsflyer','key':KEY}]})
    result=supplement_af_key(source,'adb',UID,expected_package=PKG,runner=runner,
        manifest_reader=lambda *_a,**_k:{'ok':True,'text':'<manifest package="'+PKG+'"/>'})
    assert source['_af_key_status']=='candidate'
    assert result['_af_key_status']=='verified' and usable_af_key(result)==KEY
    assert result['_af_key_evidence'][0]['package']==PKG
    assert build_backend_submission_payload(result,PKG)['af_key']==KEY
    assert parse_qs(urlparse(build_backend_url(result,PKG)).fragment.split('?',1)[1])['af_key']==[KEY]
