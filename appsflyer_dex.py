"""Bounded static recovery of strings passed to AppsFlyerLib.init.

Interprets data only: const strings and a restricted pure byte-array decoder.
No APK code, native library, Java method or network request is executed.
"""
import re
import struct
import time
import zipfile
from dataclasses import dataclass

from af_key_validation import value_check


class Unsupported(ValueError):
    pass


@dataclass(frozen=True)
class _Argument:
    position: int


class Dex:
    def __init__(self, data, deadline=None):
        self.data=data
        self.deadline=deadline
        if len(data)<112 or not data.startswith(b'dex\n') or len(data)>32*1024*1024:
            raise Unsupported('unsupported DEX')
        if self.u32(36)!=112 or self.u32(40)!=0x12345678 or self.u32(32)!=len(data):
            raise Unsupported('DEX header')
        self.str_count,self.str_off=self.pair(56)
        self.type_count,self.type_off=self.pair(64)
        self.proto_count,self.proto_off=self.pair(72)
        self.method_count,self.method_off=self.pair(88)
        self.class_count,self.class_off=self.pair(96)
        if max(self.str_count,self.type_count,self.proto_count,self.method_count,self.class_count)>250000:
            raise Unsupported('DEX tables too large')
        for count,off,width in ((self.str_count,self.str_off,4),(self.type_count,self.type_off,4),
                               (self.proto_count,self.proto_off,12),(self.method_count,self.method_off,8),
                               (self.class_count,self.class_off,32)):
            self.slice(off,count*width)
        self.cache={}
        self.code={}
        self.declared={}
        self.final_static_fields=set()
        for i in range(self.class_count):
            self.check_time()
            off=self.u32(self.class_off+i*32+24)
            if not off:continue
            counts=[]
            for _ in range(4):v,off=self.uleb(off);counts.append(v)
            if sum(counts)>250000:raise Unsupported('class data budget')
            for kind,count in enumerate(counts[:2]):
                index=0
                for _ in range(count):
                    delta,off=self.uleb(off);index+=delta
                    access,off=self.uleb(off)
                    if kind==0 and access&0x18==0x18:
                        self.final_static_fields.add(index)
            for count in counts[2:]:
                index=0
                for _ in range(count):
                    delta,off=self.uleb(off);index+=delta
                    access,off=self.uleb(off);code,off=self.uleb(off)
                    if index>=self.method_count:raise Unsupported('class method index')
                    self.declared[index]=access
                    if code:self.code[index]=(code,access)
    def check_time(self):
        if self.deadline is not None and time.monotonic()>self.deadline:raise Unsupported('APK time budget')
    def slice(self,off,size):
        if off<0 or size<0 or off+size>len(self.data):raise Unsupported('DEX bounds')
        return self.data[off:off+size]
    def u16(self,off):return struct.unpack('<H',self.slice(off,2))[0]
    def u32(self,off):return struct.unpack('<I',self.slice(off,4))[0]
    def pair(self,off):return self.u32(off),self.u32(off+4)
    def uleb(self,off):
        value=0
        for i in range(5):
            b=self.slice(off,1)[0];off+=1;value|=(b&127)<<(7*i)
            if b<128:return value,off
        raise Unsupported('invalid ULEB')
    def sleb(self,off):
        value=0
        for i in range(5):
            b=self.slice(off,1)[0];off+=1;value|=(b&127)<<(7*i)
            if b<128:
                return value-(1<<(7*(i+1))) if b&64 else value,off
        raise Unsupported('invalid SLEB')
    def exception_edges(self,index,count):
        code,_=self.code[index];tries=self.u16(code+6)
        if not tries:return []
        base=code+16+count*2+(2 if count%2 else 0)
        handlers=base+tries*8;result=[]
        for i in range(tries):
            off=base+i*8;start=self.u32(off);length=self.u16(off+4)
            pos=handlers+self.u16(off+6);n,pos=self.sleb(pos)
            if abs(n)>128:raise Unsupported('catch budget')
            addresses=[]
            for _ in range(abs(n)):
                _,pos=self.uleb(pos);addr,pos=self.uleb(pos);addresses.append(addr)
            if n<=0:addr,pos=self.uleb(pos);addresses.append(addr)
            for addr in addresses:result.append((start,start+length,addr))
        return result
    def string(self,index):
        if index>=self.str_count:raise Unsupported('string index')
        if index not in self.cache:
            off=self.u32(self.str_off+index*4);_,off=self.uleb(off)
            end=self.data.find(b'\0',off,min(len(self.data),off+4096))
            if end<0:raise Unsupported('string too long')
            self.cache[index]=self.data[off:end].decode('utf-8',errors='replace')
        return self.cache[index]
    def type(self,index):
        if index>=self.type_count:raise Unsupported('type index')
        return self.string(self.u32(self.type_off+index*4))
    def method(self,index):
        if index>=self.method_count:raise Unsupported('method index')
        off=self.method_off+index*8;owner=self.type(self.u16(off));proto=self.u16(off+2)
        if proto>=self.proto_count:raise Unsupported('proto index')
        po=self.proto_off+proto*12;params=self.u32(po+8)
        args=[]
        if params:
            n=self.u32(params)
            if n>64:raise Unsupported('too many parameters')
            args=[self.type(self.u16(params+4+i*2)) for i in range(n)]
        return owner,self.string(self.u32(off+4)),tuple(args),self.type(self.u32(po+4))
    def field(self, index):
        if not 0 <= index < self.u32(80):
            raise Unsupported('field index')
        off = self.u32(84) + index * 8
        return self.type(self.u16(off)), self.string(self.u32(off+4)), self.type(self.u16(off+2))
    def instructions(self,index):
        off,access=self.code[index];count=self.u32(off+12)
        if count>50000:raise Unsupported('method too large')
        raw=self.slice(off+16,count*2)
        units=struct.unpack('<'+'H'*count,raw)
        return units,self.u16(off),self.u16(off+2),access


def width(u,pc):
    word=u[pc];op=word&255
    if op==0 and word:
        if word==0x100:return 4+u[pc+1]*2
        if word==0x200:return 2+u[pc+1]*4
        if word==0x300:return 4+(u[pc+1]*(u[pc+2]|u[pc+3]<<16)+1)//2
        raise Unsupported('payload')
    if op in (3,6,9,0x14,0x17,0x1b,0x24,0x25,0x26,0x2a,0x2b,0x2c,0xfc,0xfd) or 0x6e<=op<=0x72 or 0x74<=op<=0x78:return 3
    if op==0x18:return 5
    if op in (0xfa,0xfb):return 4
    if op in (2,5,8,0x13,0x15,0x16,0x19,0x1a,0x1c,0x1f,0x20,0x22,0x23,0x29,0xfe,0xff) or 0x2d<=op<=0x3d or 0x44<=op<=0x6d or 0x90<=op<=0xaf or 0xd0<=op<=0xe2:return 2
    if op<=0x12 or op in (0x1d,0x1e,0x21,0x27,0x28) or 0x7b<=op<=0x8f or 0xb0<=op<=0xcf:return 1
    raise Unsupported('unsupported opcode')


def signed(v,bits):return v-(1<<bits) if v&(1<<(bits-1)) else v


def switch_targets(u, pc):
    payload = pc + signed(u[pc + 1] | u[pc + 2] << 16, 32)
    packed = u[pc] & 255 == 0x2b
    if payload < 0 or payload % 2 or payload + 2 > len(u) or u[payload] != (0x100 if packed else 0x200):
        raise Unsupported('switch payload')
    count = u[payload + 1]
    offsets = payload + (4 if packed else 2 + 2 * count)
    if count > 256 or offsets + 2 * count > len(u):
        raise Unsupported('switch payload bounds')

    def int_at(i):
        return signed(u[i] | u[i + 1] << 16, 32)

    keys = ([int_at(payload + 2) + i for i in range(count)] if packed and count else
            [int_at(payload + 2 + 2 * i) for i in range(count)])
    if any(a >= b for a, b in zip(keys, keys[1:])) or (keys and keys[-1] > 0x7fffffff):
        raise Unsupported('switch keys')
    return {key: pc + int_at(offsets + 2 * i) for i, key in enumerate(keys)}


def java_hash(text):
    if '\ufffd' in text:
        raise Unsupported('unresolved string encoding')
    raw = text.encode('utf-16-le')
    value = 0
    for i in range(0, len(raw), 2):
        value = (31 * value + raw[i] + (raw[i + 1] << 8)) & 0xffffffff
    return signed(value, 32)


def branch_condition(op, left, right):
    if op in (0x38, 0x39) and isinstance(left, str):
        return op == 0x39
    if type(left) is not int or type(right) is not int:
        return None
    return (left == right, left != right, left < right, left >= right,
            left > right, left <= right)[(op - 0x32) % 6]


def invoke_regs(u,pc):
    op=u[pc]&255;word=u[pc]
    if op in (0x74,0x75,0x76,0x77,0x78):return list(range(u[pc+2],u[pc+2]+(word>>8)))
    count=word>>12
    if count>5:raise Unsupported('invoke registers')
    packed=u[pc+2]
    return [(packed>>(i*4))&15 for i in range(min(count,4))]+([(word>>8)&15] if count==5 else [])


def array_payload(u,pc):
    target=pc+signed(u[pc+1]|u[pc+2]<<16,32)
    if target<0 or target+4>len(u) or u[target]!=0x300 or u[target+1]!=1:raise Unsupported('byte payload')
    size=u[target+2]|u[target+3]<<16
    if not 0<size<=128:raise Unsupported('byte payload size')
    words=u[target+4:target+4+(size+1)//2]
    if len(words)!=(size+1)//2:raise Unsupported('byte payload bounds')
    return list(struct.pack('<'+'H'*len(words),*words)[:size])


def decode_bytes(dex,index,args):
    """Execute only bounded, side-effect-free decoder opcodes on copied bytes."""
    u,n,ins,access=dex.instructions(index)
    if not access&8 or ins!=2 or n>64 or len(u)>256 or any(not isinstance(v,list) or len(v)>128 for v in args):
        raise Unsupported('decoder signature')
    regs={n-2:list(args[0]),n-1:list(args[1])};pc=0
    for _ in range(6000):
        dex.check_time()
        if pc<0 or pc>=len(u):raise Unsupported('decoder control flow')
        word=u[pc];op=word&255;a=(word>>8)&15;b=word>>12;aa=word>>8;step=width(u,pc)
        if pc+step>len(u):raise Unsupported('decoder bounds')
        if op==0x22:
            if dex.type(u[pc+1])!='Ljava/lang/String;':raise Unsupported('decoder object')
            regs[aa]={'string':None}
        elif op==0x21:regs[a]=len(regs[b])
        elif op==0x12:regs[a]=signed(b,4)
        elif op in (1,7):regs[a]=regs[b]
        elif op==0x35:
            if regs[a]>=regs[b]:step=signed(u[pc+1],16)
        elif op==0x34:
            if regs[a]<regs[b]:step=signed(u[pc+1],16)
        elif op==0x48:
            bb=u[pc+1]&255;cc=u[pc+1]>>8;regs[aa]=signed(regs[bb][regs[cc]],8)
        elif op==0xb7:regs[a]^=regs[b]
        elif op==0x8d:regs[a]=signed(regs[b]&255,8)
        elif op==0x4f:
            bb=u[pc+1]&255;cc=u[pc+1]>>8;regs[bb][regs[cc]]=regs[aa]&255
        elif op==0xd8:
            bb=u[pc+1]&255;cc=signed(u[pc+1]>>8,8);regs[aa]=regs[bb]+cc
        elif op==0x28:step=signed(word>>8,8)
        elif op==0x62:
            off=dex.u32(84)+u[pc+1]*8
            if (dex.type(dex.u16(off)),dex.string(dex.u32(off+4)))!=('Ljava/nio/charset/StandardCharsets;','UTF_8'):
                raise Unsupported('decoder external field')
            regs[aa]='UTF_8'
        elif op==0x70:
            method=dex.method(u[pc+1]);rr=invoke_regs(u,pc)
            if method!=('Ljava/lang/String;','<init>',('[B','Ljava/nio/charset/Charset;'),'V') or len(rr)!=3 or regs[rr[2]]!='UTF_8':
                raise Unsupported('decoder external call')
            regs[rr[0]]['string']=bytes(regs[rr[1]]).decode('utf-8')
        elif op==0x11:
            value=regs[aa]
            if not isinstance(value,dict) or not isinstance(value.get('string'),str):raise Unsupported('decoder return')
            return value['string']
        else:raise Unsupported('decoder opcode')
        pc+=step
    raise Unsupported('decoder step budget')


def destination(u, pc):
    """Scalar destination registers; arrays/calls do not overwrite registers."""
    op=u[pc]&255;aa=u[pc]>>8
    if op in (3,6,9):return u[pc+1]
    if op in (1,4,7,0x12,0x20,0x21,0x23) or 0x52<=op<=0x58 or 0x7b<=op<=0x8f or 0xb0<=op<=0xcf or 0xd0<=op<=0xd7:return aa&15
    if op in (2,5,8,0x0a,0x0b,0x0c,0x0d) or 0x13<=op<=0x1c or op==0x22 or 0x2d<=op<=0x31 or 0x44<=op<=0x4a or 0x60<=op<=0x66 or 0x90<=op<=0xaf or 0xd8<=op<=0xe2:return aa
    return None


def integer_reaching_definition(dex, index, u, target, register):
    """Recover allocation lengths only when every incoming path agrees.

    This deliberately rejects loops, switches and unknown
    producers. It never supplies strings or guessed decoder arguments.
    """
    starts=[];pc=0;pred={}
    while pc<len(u):
        dex.check_time();step=width(u,pc)
        if pc+step>len(u):return None
        if not (u[pc]&255==0 and u[pc]):starts.append(pc)
        pc+=step
    valid=set(starts)
    for pc in starts:
        op=u[pc]&255;step=width(u,pc);edges=[pc+step]
        if op in (0x2b,0x2c):return None
        if op in (0x0e,0x0f,0x10,0x11,0x27):edges=[]
        elif op==0x28:edges=[pc+signed(u[pc]>>8,8)]
        elif op==0x29:edges=[pc+signed(u[pc+1],16)]
        elif op==0x2a:edges=[pc+signed(u[pc+1]|u[pc+2]<<16,32)]
        elif 0x32<=op<=0x3d:edges.append(pc+signed(u[pc+1],16))
        for end in edges:
            if end in valid:pred.setdefault(end,[]).append(pc)
    for start,end,handler in dex.exception_edges(index,len(u)):
        if handler not in valid:return None
        for pc in starts:
            if start<=pc<end:pred.setdefault(handler,[]).append(pc)
    memo={};visiting=set();budget=[4096]
    def before(pc,r):
        key=(pc,r)
        if key in memo:return memo[key]
        budget[0]-=1
        if budget[0]<=0 or key in visiting:return None
        visiting.add(key);values=[]
        for previous in pred.get(pc,[]):
            op=u[previous]&255;word=u[previous];dest=destination(u,previous)
            # Wide producers can also destroy the following register.
            wide=op in (4,5,6,0x0b,0x16,0x17,0x18,0x19,0x45,0x53,0x61)
            if dest==r:
                if op==0x12:value=signed(word>>12,4)
                elif op==0x13:value=signed(u[previous+1],16)
                elif op==0x14:value=signed(u[previous+1]|u[previous+2]<<16,32)
                elif op==1:value=before(previous,word>>12)
                elif op==2:value=before(previous,u[previous+1])
                elif op==3:value=before(previous,u[previous+2])
                else:value=None
            elif wide and dest is not None and dest+1==r:value=None
            else:value=before(previous,r)
            values.append(value)
        visiting.remove(key)
        memo[key]=values[0] if values and all(v is not None and v==values[0] for v in values) else None
        return memo[key]
    try:return before(target,register)
    except RecursionError:return None



def caller_init_arguments(dex, index, u, targets, definitions, *, initial=None,
                          symbolic=False, resources=None, decode_strings=None):
    """Meet-over-predecessors constants, bounded to 6000 instruction transfers.

    Unknown is represented by an absent register. Delay facts until the worklist
    converges, so an early path cannot publish a key before a conflicting join.
    Arrays retain aliases within a straight path; joins drop mutable values.
    Exception handlers start unknown (no normal-path values cross exceptions).
    """
    from collections import deque
    from copy import deepcopy
    starts = {}; switches = {}; payloads = set(); pc = 0
    while pc < len(u):
        dex.check_time()
        step = width(u, pc)
        if pc + step > len(u): raise Unsupported('instruction bounds')
        if u[pc] & 255 in (0x2b, 0x2c):
            switches[pc] = switch_targets(u, pc)
        if u[pc] & 255 == 0 and u[pc]:
            payloads.add(pc)
        else:
            starts[pc] = step
        pc += step
    if not starts or 0 not in starts: return []
    edges = {}; exceptional = {}
    for pc, step in starts.items():
        dex.check_time()
        op = u[pc] & 255
        ends = [pc + step] if pc + step < len(u) else []
        if op in (0x0e, 0x0f, 0x10, 0x11, 0x27): ends = []
        elif op == 0x28: ends = [pc + signed(u[pc] >> 8, 8)]
        elif op == 0x29: ends = [pc + signed(u[pc+1], 16)]
        elif op == 0x2a: ends = [pc + signed(u[pc+1] | u[pc+2] << 16, 32)]
        elif 0x32 <= op <= 0x3d: ends.append(pc + signed(u[pc+1], 16))
        if pc in switches:
            payload = pc + signed(u[pc + 1] | u[pc + 2] << 16, 32)
            if payload not in payloads or pc + step not in starts or not set(switches[pc].values()) <= starts.keys():
                raise Unsupported('switch boundary')
        edges[pc] = set(ends)
    for start, end, handler in dex.exception_edges(index, len(u)):
        if handler not in starts: raise Unsupported('handler boundary')
        for pc in starts:
            dex.check_time()
            if start <= pc < end: exceptional.setdefault(pc, set()).add(handler)
    steps = 0
    def transfer(pc, state):
        nonlocal steps
        steps += 1; dex.check_time()
        if steps > 6000: raise Unsupported('caller step budget')
        regs, pending = deepcopy(state); found = None
        # Wide producers destroy both words; never reinterpret a wide value as key.
        op = u[pc] & 255; dest = destination(u, pc)
        wide = op in (4,5,6,0x0b,0x16,0x17,0x18,0x19,0x45,0x53,0x61) or op in (0x7d,0x7e,0x80,0x81,0x83,0x86,0x88,0x89,0x8b) or 0x9b <= op <= 0xa5 or 0xab <= op <= 0xaf or 0xbb <= op <= 0xc5 or 0xcb <= op <= 0xcf
        if wide and dest is not None:
            regs.pop(dest, None); regs.pop(dest+1, None)
            return (regs, None), None
        word=u[pc];op=word&255;aa=word>>8;a=aa&15;b=word>>12;step=width(u,pc)
        if pc+step>len(u):raise Unsupported('instruction bounds')
        if op not in (0x0a,0x0b,0x0c):pending=None
        if op==0:pass
        elif op in (0x1a,0x1b):regs[aa]=dex.string(u[pc+1] if op==0x1a else u[pc+1]|u[pc+2]<<16)
        elif op in (1,4,7):regs[a]=regs.get(b)
        elif op in (2,5,8):regs[aa]=regs.get(u[pc+1])
        elif op in (3,6,9):regs[u[pc+1]]=regs.get(u[pc+2])
        elif op==0x12:regs[a]=signed(b,4)
        elif op==0x13:regs[aa]=signed(u[pc+1],16)
        elif op==0x14:regs[aa]=signed(u[pc+1]|u[pc+2]<<16,32)
        elif switches and op in (0xb7, 0xd7):
            left = regs.get(a if op == 0xb7 else b)
            right = regs.get(b) if op == 0xb7 else signed(u[pc+1], 16)
            regs[a] = left ^ right if type(left) is int and type(right) is int else None
        elif op==0x23:
            size=regs.get(b)
            if not isinstance(size,int):size=integer_reaching_definition(dex,index,u,pc,b)
            regs[a]=[None]*size if dex.type(u[pc+1])=='[B' and isinstance(size,int) and 0<size<=128 else None
        elif op==0x26:
            if isinstance(regs.get(aa),list):
                payload=array_payload(u,pc)
                if len(payload)!=len(regs[aa]):raise Unsupported('array size mismatch')
                regs[aa][:]=payload
        elif op in (0x0a,0x0b,0x0c):regs[aa]=pending;pending=None
        elif op==0x1f:pass
        elif 0x6e<=op<=0x72 or 0x74<=op<=0x78:
            rr=invoke_regs(u,pc);sig=dex.method(u[pc+1]);pending=None
            if u[pc+1] in targets and rr:
                position = targets[u[pc+1]] if isinstance(targets, dict) else 0
                slot = position + (0 if op in (0x71, 0x77) else 1)
                arg = regs.get(rr[slot]) if slot < len(rr) else None
                if symbolic and isinstance(arg, _Argument):found=arg
                elif isinstance(arg,str) and value_check(arg)[0]:found=arg
            elif switches and op in (0x6e, 0x74) and len(rr) == 1 and isinstance(regs.get(rr[0]), str):
                value = regs[rr[0]]
                if sig == ('Ljava/lang/String;', 'hashCode', (), 'I'):
                    pending = java_hash(value)
                elif sig == ('Ljava/lang/String;', 'length', (), 'I') and '\ufffd' not in value:
                    pending = len(value.encode('utf-16-le')) // 2
            elif (resources and op in (0x6e, 0x74) and len(rr) == 2
                  and sig in {
                      ('Landroid/content/Context;', 'getString', ('I',), 'Ljava/lang/String;'),
                      ('Landroid/content/res/Resources;', 'getString', ('I',), 'Ljava/lang/String;')}):
                resource_id = regs.get(rr[1])
                if type(resource_id) is int:pending = resources.get(resource_id)
            elif op in (0x71,0x77) and len(rr)==2 and len(definitions.get(sig,[]))==1:
                helper,hi=definitions[sig][0]
                try:pending=decode_bytes(helper,hi,[regs.get(r) for r in rr])
                except (Unsupported,KeyError,TypeError,IndexError,UnicodeError,ValueError):pass
            elif (decode_strings is not None and op in (0x71, 0x77) and len(rr) == 2
                  and sig[2:] == (('Ljava/lang/String;', 'Ljava/lang/String;'), 'Ljava/lang/String;')
                  and all(isinstance(regs.get(r), str) for r in rr)):
                pending = decode_strings(sig, tuple(regs[r] for r in rr))
            for r in rr:
                if isinstance(regs.get(r),list):
                    mutated=regs[r]
                    for register in list(regs):
                        if regs[register] is mutated:regs[register]=None
        elif op in (0x27,0x28,0x29,0x2a,0x2b,0x2c) or 0x32<=op<=0x3d or 0x0e<=op<=0x11:
            pending=None
        else:
            # Unknown producers invalidate their destination;
            # they never manufacture a constant or trusted key.
            if op in (0x20,0x21) or 0x52<=op<=0x58 or 0x7b<=op<=0x8f or 0xb0<=op<=0xcf or 0xd0<=op<=0xd7:regs[a]=None
            elif 0x4b<=op<=0x51:
                for register in list(regs):
                    if isinstance(regs[register],list):regs[register]=None
            elif 0x59<=op<=0x5f or 0x67<=op<=0x6d or op in (0x1d,0x1e):pass
            else:regs[aa]=None
        return ({r: value for r, value in regs.items() if value is not None}, pending), found
    if switches:
        # Keep paths separate so distinct dispatcher constants do not become
        # unknown at the loop header. Every reachable state at a call must agree.
        work = deque([(0, (initial or {}, None))])
        visited = set()
        results = {}
        while work:
            pc, state = work.popleft()
            if pc not in starts:
                raise Unsupported('branch boundary/payload')
            regs, pending = state
            if any(isinstance(value, list) for value in regs.values()) or isinstance(pending, list):
                raise Unsupported('mutable array in switch caller')
            key = (pc, tuple(sorted(regs.items())), pending)
            if key in visited:
                continue
            visited.add(key)
            output, found = transfer(pc, state)
            op = u[pc] & 255
            if (0x6e <= op <= 0x72 or 0x74 <= op <= 0x78) and u[pc+1] in targets:
                results.setdefault(pc, set()).add(found)
            next_steps = edges[pc]
            if pc in switches:
                selector = regs.get(u[pc] >> 8)
                if type(selector) is not int:
                    raise Unsupported('unknown switch selector')
                next_steps = (switches[pc].get(selector, pc + starts[pc]),)
            elif 0x32 <= op <= 0x3d:
                word = u[pc] >> 8
                left, right = ((regs.get(word), 0) if op >= 0x38 else
                               (regs.get(word & 15), regs.get(word >> 4)))
                decision = branch_condition(op, left, right)
                if decision is not None:
                    next_steps = (pc + (signed(u[pc + 1], 16) if decision else starts[pc]),)
            handlers = exceptional.get(pc, ())
            work.extend((target, output) for target in next_steps if target not in handlers)
            work.extend((handler, ({}, None)) for handler in handlers)
        return [(pc, next(iter(values)) if len(values) == 1 else None) for pc, values in results.items()]

    incoming = {0: {None: (initial or {}, None)}}; states = {}; outputs = {}
    work = deque([0]); queued = {0}
    def meet(values):
        if len(values) == 1: return deepcopy(values[0])
        regs = {r: value for r, value in values[0][0].items()
                if isinstance(value, (str, int, _Argument)) and all(type(v[0].get(r)) is type(value) and v[0].get(r) == value for v in values[1:])}
        pending = values[0][1]
        if not isinstance(pending, str) or not all(v[1] == pending for v in values): pending = None
        return regs, pending
    while work:
        pc = work.popleft(); queued.remove(pc)
        state = meet(list(incoming[pc].values()))
        if pc in states and states[pc] == state: continue
        states[pc] = state
        output, _ = transfer(pc, state)
        if pc in outputs and outputs[pc] == output: continue
        outputs[pc] = output
        for target in edges[pc] | exceptional.get(pc, set()):
            if target not in starts: raise Unsupported('branch boundary/payload')
            # Exceptions invalidate all register evidence, even if a normal edge
            # also reaches this handler; conservatively treat both as unknown.
            next_state = ({}, None) if target in exceptional.get(pc, set()) else output
            incoming.setdefault(target, {})[pc] = next_state
            if target not in queued: work.append(target); queued.add(target)
    facts = []
    for pc, state in states.items():
        if u[pc] & 255 in (0x6e,0x6f,0x70,0x71,0x72,0x74,0x75,0x76,0x77,0x78) and u[pc+1] in targets:
            _, value = transfer(pc, state)
            if value is not None or symbolic: facts.append((pc, value))
    return facts


def read_sdk_builds(apk_path, candidates, *, max_seconds=3):
    """Read release constants assigned in the known SDK class initializer."""
    deadline = time.monotonic() + max_seconds
    owners = {'L' + name.replace('.', '/') + ';': name for name, _ in candidates}
    definitions = set()
    matches = set()
    with zipfile.ZipFile(apk_path) as apk:
        dexes = [i for i in apk.infolist() if re.fullmatch(r'classes\d*\.dex', i.filename)]
        if len(dexes) > 20 or sum(i.file_size for i in dexes) > 128 * 1024 * 1024:
            raise Unsupported('APK DEX budget')
        for info in dexes:
            if time.monotonic() > deadline:
                raise Unsupported('APK time budget')
            if info.file_size > 32 * 1024 * 1024:
                raise Unsupported('DEX size budget')
            data = apk.read(info)
            if not any(owner.encode() in data for owner in owners):
                continue
            dex = Dex(data, deadline)
            for index in range(dex.class_count):
                dex.check_time()
                offset = dex.class_off + index * 32
                owner_id = dex.u32(offset)
                owner = dex.type(owner_id)
                if owner not in owners:
                    continue
                if owner in definitions:
                    return set()
                definitions.add(owner)
                parent = dex.u32(offset + 8)
                if parent == 0xffffffff or dex.type(parent) != 'Lcom/appsflyer/AppsFlyerLib;':
                    continue
                for method in dex.code:
                    dex.check_time()
                    row = dex.method_off + method * 8
                    if dex.u16(row) != owner_id or dex.string(dex.u32(row + 4)) != '<clinit>':
                        continue
                    units, _, _, _ = dex.instructions(method)
                    constants = {}
                    pc = 0
                    while pc < len(units):
                        step = width(units, pc)
                        next_pc = pc + step
                        if (units[pc] & 255 in (0x1a, 0x1b) and next_pc + 1 < len(units)
                                and units[next_pc] & 255 == 0x69 and units[next_pc] >> 8 == units[pc] >> 8):
                            field_owner, _, field_type = dex.field(units[next_pc + 1])
                            if field_owner == owner and field_type == 'Ljava/lang/String;':
                                string_id = units[pc + 1] | (units[pc + 2] << 16 if step == 3 else 0)
                                constants.setdefault(dex.string(string_id), set()).add(units[next_pc + 1])
                        pc = next_pc
                    for (name, number), (version, _) in candidates.items():
                        major_minor = version.rsplit('.', 2)[0]
                        if (name == owners[owner] and number in constants and major_minor in constants
                                and len(constants[number] | constants[major_minor]) > 1):
                            matches.add((name, number))
    return matches


def recover_init_keys(apk_path, *, max_seconds=12, diagnostics=None):
    started=time.monotonic();dexes=[];definitions={};facts=[];needs_forwarding=False
    skipped_signatures=set(); string_decoder=None; decoded_strings={}
    def signature(dex,index):
        try:
            return dex.method(index)
        except Unsupported as exc:
            # Generated methods (for example Compose) can have large valid
            # signatures. They cannot be our bounded decoder/init target.
            # Keep structural errors and the shared time budget fail-closed.
            dex.check_time()
            if str(exc)!='too many parameters':raise
            key=(id(dex),index)
            if key not in skipped_signatures and diagnostics is not None and len(diagnostics)<200:
                diagnostics.append({'method_index':index,'reason':'skipped_large_signature'})
            skipped_signatures.add(key)
            return None

    def decode_strings(sig, args):
        nonlocal string_decoder
        if (sig, args) not in decoded_strings:
            if string_decoder is None:
                from appsflyer_string_decoder import StringDecoder
                string_decoder = StringDecoder(dexes, signature)
            try:
                value = string_decoder.decode(sig, args)
            except (Unsupported, ValueError, TypeError, KeyError, IndexError, AttributeError, struct.error):
                value = None
            decoded_strings[sig, args] = value
        return decoded_strings[sig, args]
    with zipfile.ZipFile(apk_path) as apk:
        infos=[i for i in apk.infolist() if re.fullmatch(r'classes\d*\.dex',i.filename)]
        if len(infos)>20 or sum(i.file_size for i in infos)>128*1024*1024:raise Unsupported('APK DEX budget')
        for info in infos:
            if time.monotonic()-started>max_seconds:raise Unsupported('APK time budget')
            if info.file_size>32*1024*1024:raise Unsupported('DEX size budget')
            dex=Dex(apk.read(info),started+max_seconds);dexes.append((info.filename,dex))
            for index in dex.code:
                dex.check_time()
                sig=signature(dex,index)
                # Only byte[] -> String helpers are eligible for interpretation.
                if sig and sig[2:]==(('[B','[B'),'Ljava/lang/String;'):
                    definitions.setdefault(sig,[]).append((dex,index))
        for name,dex in dexes:
            targets=set()
            for i in range(dex.method_count):
                dex.check_time()
                m=signature(dex,i)
                if m and m[0]=='Lcom/appsflyer/AppsFlyerLib;' and m[1]=='init' and m[2] and m[2][0]=='Ljava/lang/String;':targets.add(i)
            if not targets:continue
            for index in dex.code:
                if time.monotonic()-started>max_seconds:raise Unsupported('APK time budget')
                if signature(dex,index) is None:continue
                try:u,_,_,_=dex.instructions(index)
                except (Unsupported,struct.error):continue
                # Inspect only callers of the exact AppsFlyer init method.
                # Other methods may contain many unrelated decoder calls.
                try:
                    scan=0;has_init=False
                    while scan<len(u):
                        op=u[scan]&255;step=width(u,scan)
                        if scan+step>len(u):raise Unsupported('instruction bounds')
                        if (0x6e<=op<=0x72 or 0x74<=op<=0x78) and u[scan+1] in targets:has_init=True
                        scan+=step
                    if not has_init:continue
                except (Unsupported,IndexError):continue
                pc=0
                try:
                    recovered=caller_init_arguments(dex,index,u,targets,definitions,symbolic=True,
                                                    decode_strings=decode_strings)
                    for pc,arg in recovered:
                        if arg is None:
                            needs_forwarding=True
                            if diagnostics is not None and len(diagnostics)<200:
                                diagnostics.append({'stage': 'apk_init_argument', 'dex': name, 'pc': pc,
                                                    'error': 'init argument could not be resolved'})
                            continue
                        facts.append({'value':arg,'source':'apk_init_argument','dex':name,
                                      'caller':dex.method(index)[0]+'.'+dex.method(index)[1],
                                      'instruction':pc,'method':'AppsFlyerLib.init first argument'})
                except (Unsupported,IndexError,KeyError,ValueError,TypeError,struct.error) as exc:
                    if diagnostics is not None and len(diagnostics)<200:
                        diagnostics.append({'stage':'apk_init_argument', 'dex':name,
                                            'caller':dex.method(index)[:2], 'pc':pc,'error':str(exc)})
                    continue

        # Resolve only actual init sinks and proven parameter forwarding. A
        # resource name or string-pool occurrence alone is never a key fact.
        from apk_string_resources import string_resources, ResourceError
        from appsflyer_wrappers import recover_forwarded_keys
        if needs_forwarding:
            resources = {}
            try:
                info = apk.getinfo('resources.arsc')
                if info.file_size > 32 * 1024 * 1024:raise ResourceError('resource size budget')
                resources = string_resources(apk.read(info), deadline=started+max_seconds)
            except (KeyError, ResourceError, UnicodeError, struct.error):
                pass
            try:
                facts.extend(recover_forwarded_keys(dexes, definitions, resources, signature=signature,
                                                    decode_strings=decode_strings))
            except (Unsupported, IndexError, KeyError, ValueError, TypeError, struct.error) as exc:
                if diagnostics is not None and len(diagnostics) < 200:
                    diagnostics.append({'stage':'forwarding', 'error':str(exc)})

    return list({(f['value'],f['dex'],f['caller'],f['instruction']):f for f in facts}.values())
