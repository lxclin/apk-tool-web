"""Bounded static recovery of strings passed to AppsFlyerLib.init.

Interprets data only: const strings and a restricted pure byte-array decoder.
No APK code, native library, Java method or network request is executed.
"""
import re
import struct
import time
import zipfile

from af_key_validation import value_check


class Unsupported(ValueError):
    pass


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
        for i in range(self.class_count):
            self.check_time()
            off=self.u32(self.class_off+i*32+24)
            if not off:continue
            counts=[]
            for _ in range(4):v,off=self.uleb(off);counts.append(v)
            if sum(counts)>250000:raise Unsupported('class data budget')
            for _ in range(counts[0]+counts[1]):
                _,off=self.uleb(off);_,off=self.uleb(off)
            for count in counts[2:]:
                index=0
                for _ in range(count):
                    delta,off=self.uleb(off);index+=delta
                    access,off=self.uleb(off);code,off=self.uleb(off)
                    if index>=self.method_count:raise Unsupported('class method index')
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


def recover_init_keys(apk_path, *, max_seconds=12, diagnostics=None):
    started=time.monotonic();dexes=[];definitions={};facts=[]
    skipped_signatures=set()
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
                    scan=0;has_init=False;branch_targets=set()
                    while scan<len(u):
                        op=u[scan]&255;step=width(u,scan)
                        if scan+step>len(u):raise Unsupported('instruction bounds')
                        if (0x6e<=op<=0x72 or 0x74<=op<=0x78) and u[scan+1] in targets:has_init=True
                        if op in (0x2b,0x2c):raise Unsupported('switch caller')
                        if op==0x28:branch_targets.add(scan+signed(u[scan]>>8,8))
                        elif op==0x29 or 0x32<=op<=0x3d:branch_targets.add(scan+signed(u[scan+1],16))
                        elif op==0x2a:branch_targets.add(scan+signed(u[scan+1]|u[scan+2]<<16,32))
                        scan+=step
                    branch_targets.update(handler for _,_,handler in dex.exception_edges(index,len(u)))
                    if not has_init:continue
                except (Unsupported,IndexError):continue
                regs={};pc=0;pending=None
                try:
                    while pc<len(u):
                        if pc in branch_targets:regs.clear();pending=None
                        word=u[pc];op=word&255;aa=word>>8;a=aa&15;b=word>>12;step=width(u,pc)
                        if pc+step>len(u):raise Unsupported('instruction bounds')
                        if op not in (0x0a,0x0b,0x0c):pending=None
                        if op==0 and word:pc+=step;continue
                        if op in (0x1a,0x1b):regs[aa]=dex.string(u[pc+1] if op==0x1a else u[pc+1]|u[pc+2]<<16)
                        elif op in (1,4,7):regs[a]=regs.get(b)
                        elif op in (2,5,8):regs[aa]=regs.get(u[pc+1])
                        elif op in (3,6,9):regs[u[pc+1]]=regs.get(u[pc+2])
                        elif op==0x12:regs[a]=signed(b,4)
                        elif op==0x13:regs[aa]=signed(u[pc+1],16)
                        elif op==0x14:regs[aa]=signed(u[pc+1]|u[pc+2]<<16,32)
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
                                arg=regs.get(rr[1] if op not in (0x71,0x77) else rr[0])
                                if isinstance(arg,str) and value_check(arg)[0]:
                                    facts.append({'value':arg,'source':'apk_init_argument','dex':name,
                                                  'caller':dex.method(index)[0]+'.'+dex.method(index)[1],
                                                  'instruction':pc,'method':'AppsFlyerLib.init first argument'})
                            elif op in (0x71,0x77) and len(rr)==2 and len(definitions.get(sig,[]))==1:
                                helper,hi=definitions[sig][0]
                                try:pending=decode_bytes(helper,hi,[regs.get(r) for r in rr])
                                except (Unsupported,KeyError,TypeError,IndexError,UnicodeError,ValueError):pass
                            for r in rr:
                                if isinstance(regs.get(r),list):
                                    mutated=regs[r]
                                    for register in list(regs):
                                        if regs[register] is mutated:regs[register]=None
                        elif op in (0x27,0x28,0x29,0x2a,0x2b,0x2c) or 0x32<=op<=0x3d or 0x0e<=op<=0x11:
                            regs.clear();pending=None
                        else:
                            # Unknown producers invalidate their destination;
                            # they never manufacture a constant or trusted key.
                            if op in (0x20,0x21) or 0x52<=op<=0x58 or 0x7b<=op<=0x8f or 0xb0<=op<=0xcf or 0xd0<=op<=0xd7:regs[a]=None
                            elif 0x4b<=op<=0x51:
                                for register in list(regs):
                                    if isinstance(regs[register],list):regs[register]=None
                            elif 0x59<=op<=0x5f or 0x67<=op<=0x6d or op in (0x1d,0x1e):pass
                            else:regs[aa]=None
                        pc+=step
                except (Unsupported,IndexError,KeyError,ValueError,TypeError,struct.error) as exc:
                    if diagnostics is not None and len(diagnostics)<200:
                        diagnostics.append({'dex':name,'caller':dex.method(index)[:2], 'pc':pc,'error':str(exc)})
                    continue
    return list({(f['value'],f['dex'],f['caller'],f['instruction']):f for f in facts}.values())
