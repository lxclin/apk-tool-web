"""Synthetic DEX fixtures use invented keys, owners and instruction data."""
import struct
import zipfile
import pytest
from appsflyer_dex import Dex,Unsupported,recover_init_keys,decode_bytes,integer_reaching_definition

KEY='ExampleDeveloperKeyABC'

def uleb(n):
    out=bytearray()
    while n>127:out.append((n&127)|128);n>>=7
    out.append(n);return bytes(out)


def make_dex(caller,decoder=None,*,owner='Lcom/appsflyer/AppsFlyerLib;',literal=KEY,with_is_empty=False,extra_literal=None,string_decoder=False):
    types=['Lcom/example/Startup;',owner,'Ljava/lang/String;','V','[B',
           'Ljava/nio/charset/Charset;','Ljava/nio/charset/StandardCharsets;',
           'Lcom/example/Obfuscated;','Lcom/appsflyer/share/AppsFlyerConversionListener;',
           'Landroid/content/Context;']
    strings=types+['run','init','decode','<init>','UTF_8',literal]
    if with_is_empty:
        types += ['Landroid/text/TextUtils;', 'Z']
        strings += ['Landroid/text/TextUtils;', 'Z', 'isEmpty']
    if extra_literal is not None:strings.append(extra_literal)
    decoder_super = 0xffffffff
    if string_decoder:
        decoder_super = len(types)
        types.append('Ljava/lang/Object;')
        strings.extend(('Ljava/lang/Object;', 'getBytes'))
    data=bytearray(112)
    def reserve(n):off=len(data);data.extend(bytes(n));return off
    def add(raw):off=len(data);data.extend(raw);return off
    def put(off,*values):struct.pack_into('<'+'I'*len(values),data,off,*values)
    def align():
        while len(data)%4:data.append(0)
    extra_methods = int(with_is_empty) + int(string_decoder)
    so=reserve(len(strings)*4);to=reserve(len(types)*4);po=reserve((4+extra_methods)*12)
    fo=reserve(8);mo=reserve((4+extra_methods)*8);co=reserve((2 if decoder else 1)*32)
    for i,s in enumerate(strings):put(so+4*i,add(uleb(len(s))+s.encode()+b'\0'))
    for i,t in enumerate(types):put(to+4*i,strings.index(t))
    protos=[([],3),([2,8,9],1),([2,2] if string_decoder else [4,4],2),([4,5],3)]
    if with_is_empty:protos += [([2],11)]
    if string_decoder:protos += [([],4)]
    for i,(args,ret) in enumerate(protos):
        align();args_off=add(struct.pack('<I'+'H'*len(args),len(args),*args)) if args else 0
        put(po+i*12,0,ret,args_off)
    struct.pack_into('<HHI',data,fo,6,5,14)
    methods=[(0,0,10),(1,1,11),(7,2,12),(2,3,13)]
    if with_is_empty:methods += [(10,4,18)]
    if string_decoder:methods += [(2,len(protos)-1,strings.index('getBytes'))]
    for i,(owner_idx,proto,name) in enumerate(methods):
        struct.pack_into('<HHI',data,mo+i*8,owner_idx,proto,name)
    for i,(method,units,registers,ins) in enumerate([(0,caller,8,0)]+([(2,decoder,10,2)] if decoder else [])):
        align();code=add(struct.pack('<HHHHII',registers,ins,5,0,0,len(units))+struct.pack('<'+'H'*len(units),*units))
        classdata=add(b'\0\0\1\0'+uleb(method)+uleb(8)+uleb(code))
        put(co+i*32,0 if i==0 else 7,1,0xffffffff if i==0 else decoder_super,0,0xffffffff,0,classdata,0)
    data[:8]=b'dex\n035\0'
    put(32,len(data),112,0x12345678)
    for off,count,table in [(56,len(strings),so),(64,len(types),to),(72,len(protos),po),(80,1,fo),(88,len(methods),mo),(96,2 if decoder else 1,co)]:put(off,count,table)
    return bytes(data)


def apk(tmp_path,*dexes):
    p=tmp_path/'sample.apk'
    with zipfile.ZipFile(p,'w') as z:
        for i,d in enumerate(dexes):z.writestr('classes'+(str(i+1) if i else '')+'.dex',d)
    return p


def test_exact_init_argument_and_unrelated_string_is_ignored(tmp_path):
    # Key is v1, receiver v0. const-string v4 is an unrelated parameter name.
    code=[0x011a,15,0x041a,10,0x406e,1,0x3210,0x0e]
    facts=recover_init_keys(apk(tmp_path,make_dex(code)))
    assert [f['value'] for f in facts]==[KEY]
    assert facts[0]['source']=='apk_init_argument'
    assert not recover_init_keys(apk(tmp_path,make_dex([0x011a,15,0x0e])))
    assert not recover_init_keys(apk(tmp_path,make_dex(code,owner='Lcom/example/OtherSDK;')))
    assert not recover_init_keys(apk(tmp_path,make_dex(code,literal='currentLangCode')))


def test_sdk_build_requires_constants_written_by_the_sdk_class_initializer(tmp_path):
    from appsflyer_dex import read_sdk_builds

    owner = 'com.appsflyer.internal.AFa1ySDK'
    candidates = {(owner, '360'): ('6.17.4.360', '')}
    code = [0x1a, 15, 0x69, 0, 0x1a, 16, 0x69, 1, 0x0e]
    data = bytearray(make_dex(code, literal='360', extra_literal='6.17'))
    dex = Dex(bytes(data))
    def replace_string(index, text):
        struct.pack_into('<I', data, dex.str_off + index * 4, len(data))
        data.extend(uleb(len(text)) + text.encode() + b'\0')
    replace_string(0, 'Lcom/appsflyer/internal/AFa1ySDK;')
    replace_string(10, '<clinit>')
    struct.pack_into('<I', data, dex.class_off + 8, 1)
    struct.pack_into('<II', data, 80, 2, len(data))
    data.extend(struct.pack('<HHIHHI', 0, 2, 10, 0, 2, 14))
    struct.pack_into('<I', data, 32, len(data))
    path = apk(tmp_path, data)
    assert read_sdk_builds(path, candidates) == {(owner, '360')}
    assert not read_sdk_builds(path, {(owner, '361'): ('6.17.4.361', '')})
    assert not read_sdk_builds(apk(tmp_path, data, data), candidates)


@pytest.mark.parametrize('overwrite',[[0x1154,0],[0x1121],[0x1112],[0x011a,10]])
def test_overwritten_register_does_not_reuse_old_string(tmp_path,overwrite):
    code=[0x011a,15]+overwrite+[0x406e,1,0x3210,0x0e]
    assert not recover_init_keys(apk(tmp_path,make_dex(code)))


def decoder_units():
    return [0x0022,2,0x8121,0x9221,0x0312,0x3401,0x4501,0x1435,18,0x2534,3,
            0x3501,0x0648,0x0408,0x0748,0x0509,0x76b7,0x668d,0x064f,0x0408,
            0x04d8,0x0104,0x05d8,0x0105,0xef28,0x0962,0,0x3070,3,0x0980,0x0011]


def encoded_caller(*,move_result=True,allocation_delta=0,intervening=None):
    mask=b'\x92\x34\xaf'
    encoded=bytes(v^mask[i%len(mask)] for i,v in enumerate(KEY.encode()))
    code=[0x0013,len(encoded)+allocation_delta,0x0023,4,0x0026,0,0,
          0x0113,len(mask),0x1123,4,0x0126,0,0,0x2071,2,0x0010]
    if intervening:code+=intervening
    if move_result:code+=[0x010c]
    code+=[0x406e,1,0x3210,0x0e]
    for position,raw in ((4,encoded),(11,mask)):
        if len(code)%2:code.append(0)
        target=len(code);code[position+1]=target-position
        padded=raw+b'\0'*(len(raw)%2)
        code += [0x300,1,len(raw),0]+list(struct.unpack('<'+'H'*(len(padded)//2),padded))
    return code


def test_restricted_decoder_recovers_init_argument(tmp_path):
    facts=recover_init_keys(apk(tmp_path,make_dex(encoded_caller(),decoder_units())))
    assert [f['value'] for f in facts]==[KEY]


def test_cross_dex_helper_is_resolved_without_owner_name_rule(tmp_path):
    # Caller-only dex references the helper; helper definition lives in another dex.
    first=make_dex(encoded_caller());second=make_dex([0x0e],decoder_units())
    assert recover_init_keys(apk(tmp_path,first,second))[0]['value']==KEY


@pytest.mark.parametrize('kwargs',[{'move_result':False},{'allocation_delta':1},
                                  {'intervening':[0x0412]}])
def test_decoder_cannot_create_key_from_wrong_array_or_stale_result(tmp_path,kwargs):
    assert not recover_init_keys(apk(tmp_path,make_dex(encoded_caller(**kwargs),decoder_units())))


def test_unknown_decoder_call_is_never_executed(tmp_path):
    units=decoder_units();units[27]=0x3071;units[28]=1
    assert not recover_init_keys(apk(tmp_path,make_dex(encoded_caller(),units)))


def test_numeric_length_reaching_paths_must_agree():
    code=[0x0413,22,0x0538,4,0x0413,23,0x4023,4,0x0e]
    d=Dex(make_dex(code));u,*_=d.instructions(0)
    assert integer_reaching_definition(d,0,u,6,4) is None
    code=[0x0413,22,0x0538,3,0,0x4023,4,0x0e]
    d=Dex(make_dex(code));u,*_=d.instructions(0)
    assert integer_reaching_definition(d,0,u,5,4)==22


def test_limits_and_malformed_dex_fail_without_guessing(tmp_path):
    with pytest.raises(Unsupported):Dex(b'dex\n035\0')
    with pytest.raises(Unsupported):recover_init_keys(apk(tmp_path,make_dex([0x0e])),max_seconds=-1)
    damaged=bytearray(make_dex([0x0e]));struct.pack_into('<I',damaged,56,999999)
    with pytest.raises(Unsupported):recover_init_keys(apk(tmp_path,damaged))
    assert not recover_init_keys(apk(tmp_path,make_dex([0x011a,65535,0x406e,1,0x3210,0x0e])))


def test_branch_join_cannot_inherit_constant_from_only_one_path(tmp_path):
    code=[0x0238,4,0x011a,15,0x406e,1,0x3210,0x0e]
    assert not recover_init_keys(apk(tmp_path,make_dex(code)))


def test_const_string_survives_isempty_forward_branch_to_init(tmp_path):
    # v4=key; TextUtils.isEmpty(v4); v7=result; if-eqz v7 -> return;
    # fallthrough AppsFlyerLib.init(receiver=v0, first argument=v4).
    code=[0x041a,15,0x1071,4,4,0x070a,0x0738,5,0x406e,1,0x3240,0x0e]
    path=apk(tmp_path,make_dex(code,with_is_empty=True))
    with zipfile.ZipFile(path,'w') as z:z.writestr('classes6.dex',make_dex(code,with_is_empty=True))
    facts=recover_init_keys(path)
    assert [(f['value'],f['source'],f['dex'],f['instruction']) for f in facts]==[(KEY,'apk_init_argument','classes6.dex',8)]


@pytest.mark.parametrize('overwrite',[[0x0412],[0x041a,10],[0x0462,0],[0x0316,0]])
def test_branch_join_drops_overwritten_key_in_either_word(tmp_path,overwrite):
    # Both paths reach init; one path destroys v4 (last case overwrites v3/v4).
    code=[0x041a,15,0x0738,2+len(overwrite),*overwrite,0x406e,1,0x3240,0x0e]
    assert not recover_init_keys(apk(tmp_path,make_dex(code)))


def test_branch_join_requires_key_known_on_every_predecessor(tmp_path):
    code=[0x0738,4,0x041a,15,0x406e,1,0x3240,0x0e]
    assert not recover_init_keys(apk(tmp_path,make_dex(code)))


def test_equal_constants_at_diamond_join_are_preserved(tmp_path):
    code=[0x0738,5,0x041a,15,0x0328,0x041a,15,0x406e,1,0x3240,0x0e]
    assert [f['value'] for f in recover_init_keys(apk(tmp_path,make_dex(code)))]==[KEY]


def test_two_valid_keys_on_different_predecessors_are_not_guessed(tmp_path):
    code=[0x0738,5,0x041a,15,0x0328,0x041a,16,0x406e,1,0x3240,0x0e]
    assert not recover_init_keys(apk(tmp_path,make_dex(code,extra_literal='AnotherDeveloperKeyABC')))


def test_separate_init_calls_preserve_multi_value_conflict_semantics(tmp_path):
    from af_key_validation import apply_verified_key,usable_af_key
    code=[0x041a,15,0x406e,1,0x3240,0x041a,16,0x406e,1,0x3240,0x0e]
    facts=recover_init_keys(apk(tmp_path,make_dex(code,extra_literal='AnotherDeveloperKeyABC')))
    assert {f['value'] for f in facts}=={KEY,'AnotherDeveloperKeyABC'}
    checked=apply_verified_key({},facts)
    assert checked['_af_key_status']=='conflict' and not usable_af_key(checked)


def test_loop_backedge_cannot_publish_transient_constant(tmp_path):
    code=[0x041a,15,0x406e,1,0x3240,0x0412,0x0738,0xfffc,0x0e]
    assert not recover_init_keys(apk(tmp_path,make_dex(code)))


def test_unreachable_init_does_not_supply_a_key(tmp_path):
    code=[0x0828,0x041a,15,0x406e,1,0x3240,0,0,0x0e]
    assert not recover_init_keys(apk(tmp_path,make_dex(code)))


def test_branch_cannot_enter_instruction_operand_or_payload(tmp_path):
    code=[0x041a,15,0x0738,3,0x406e,1,0x3240,0x0e]
    assert not recover_init_keys(apk(tmp_path,make_dex(code)))


def test_exception_handler_does_not_inherit_normal_path_key(tmp_path,monkeypatch):
    monkeypatch.setattr(Dex,'exception_edges',lambda *args:[(0,2,4)])
    code=[0x041a,15,0,0,0x406e,1,0x3240,0x0e]
    assert not recover_init_keys(apk(tmp_path,make_dex(code)))


def test_invalid_switch_reports_unsupported_init_caller(tmp_path):
    code=[0x041a,15,0x072b,3,0,0x406e,1,0x3240,0x0e]
    diagnostics = []
    assert not recover_init_keys(apk(tmp_path,make_dex(code)), diagnostics=diagnostics)
    assert diagnostics[0]['stage'] == 'apk_init_argument'
    assert diagnostics[0]['error'] == 'switch payload'


@pytest.mark.parametrize('sparse', [False, True])
@pytest.mark.parametrize('selector, external, expected', [(1, False, KEY), (1, True, None), (0, False, None)])
def test_switch_selects_proven_string_decoder_argument(tmp_path, sparse, selector, external, expected):
    # Selector v0 chooses between return and decoding two literal strings.
    code = [0x12 | (selector << 12), 0x2c if sparse else 0x2b, 17, 0, 0x0e,
            0x021a, 15, 0x031a, 16, 0x2071, 2, 0x0032, 0x010c,
            0x406e, 1, 0x3210, 0x0e]
    code += [0, 0x200 if sparse else 0x100, 1, 1, 0, 4, 0]
    decoder = [0x106e, 1 if external else 4, 8, 0x080c,
               0x106e, 4, 9, 0x090c] + decoder_units()
    encoded = ''.join(chr(ord(c) ^ 1) for c in KEY)
    fixture = make_dex(code, decoder, literal=encoded, extra_literal='\x01', string_decoder=True)
    facts = recover_init_keys(apk(tmp_path, fixture))
    assert [f['value'] for f in facts] == ([expected] if expected else [])


def test_switch_paths_with_different_init_values_cannot_promote_either(tmp_path):
    # The reachable case branches on unknown v7. Both paths call the same sink.
    code = [0x1012, 0x2b, 17, 0, 0x0e, 0x0738, 5,
            0x011a, 15, 0x0428, 0, 0x011a, 16,
            0x406e, 1, 0x3210, 0x0e]
    code += [0, 0x100, 1, 1, 0, 4, 0]
    diagnostics = []
    assert not recover_init_keys(apk(tmp_path, make_dex(code, extra_literal='OtherPlausibleKey')),
                                 diagnostics=diagnostics)
    assert diagnostics and diagnostics[0]['pc'] == 13


def test_excessive_caller_work_never_publishes_partial_facts(tmp_path):
    code=[0x041a,15,0x406e,1,0x3240]+[0]*6001+[0x0e]
    assert not recover_init_keys(apk(tmp_path,make_dex(code)))


def large_signature(dex,proto=2):
    data=bytearray(dex)
    while len(data)%4:data.append(0)
    offset=len(data);data+=struct.pack('<I'+'H'*65,65,*([2]*65))
    table=struct.unpack_from('<I',data,76)[0]
    struct.pack_into('<I',data,table+proto*12+8,offset)
    struct.pack_into('<I',data,32,len(data))
    return bytes(data)


@pytest.mark.parametrize('defined',[False,True])
def test_unrelated_large_signature_does_not_abort_other_init_calls(tmp_path,defined):
    code=[0x011a,15,0x406e,1,0x3210,0x0e]
    fixture=make_dex(code,decoder_units() if defined else None)
    diag=[]
    assert recover_init_keys(apk(tmp_path,large_signature(fixture)),diagnostics=diag)[0]['value']==KEY
    assert any(x.get('reason')=='skipped_large_signature' for x in diag)


def test_oversized_init_signature_is_not_interpreted(tmp_path):
    code=[0x011a,15,0x406e,1,0x3210,0x0e]
    assert not recover_init_keys(apk(tmp_path,large_signature(make_dex(code),proto=1)))


def test_invalid_signature_tables_still_abort_instead_of_being_skipped(tmp_path):
    data=bytearray(make_dex([0x0e]));table=struct.unpack_from('<I',data,76)[0]
    struct.pack_into('<I',data,table+2*12+8,len(data)+400)
    with pytest.raises(Unsupported,match='DEX bounds'):
        recover_init_keys(apk(tmp_path,data))
