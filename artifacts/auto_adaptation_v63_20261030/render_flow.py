"""Deterministic Chinese engineering diagram, exported as PNG and editable SVG."""
from pathlib import Path
from xml.sax.saxutils import escape
import json, math
from PIL import Image, ImageDraw, ImageFont

OUT=Path(__file__).resolve().parent
W=3300
FONT='/System/Library/Fonts/Supplemental/Arial Unicode.ttf'
BOLD='/System/Library/Fonts/STHeiti Medium.ttc'
BG='#f4f7fb'; INK='#18283c'; MUTED='#53667e'; BLUE='#2563eb'; TEAL='#087f8c'; GREEN='#178157'; AMBER='#a96407'; RED='#b34748'
FONTS={}
def font(size,bold=False):
    key=(size,bold)
    if key not in FONTS:FONTS[key]=ImageFont.truetype(BOLD if bold else FONT,size)
    return FONTS[key]
measure=ImageDraw.Draw(Image.new('RGB',(1,1)))
def wrap(text,size,width,bold=False):
    rows=[]
    for paragraph in text.split('\n'):
        if not paragraph: rows.append('');continue
        current=''
        for ch in paragraph:
            candidate=current+ch
            if current and measure.textlength(candidate,font=font(size,bold))>width:
                rows.append(current);current=ch
            else:current=candidate
        rows.append(current)
    return rows

def card(title,body='',tone='blue',tag=None):return dict(title=title,body=body,tone=tone,tag=tag)
PANELS=[
 dict(n='01',title='今日名单 · 预检 · 安装',color=BLUE,kicker='先筛任务，再判断能否进入检测',cards=[
  card('读取今日 Asana 执行区段','取得任务GID、包名、UP2 AppID与历史状态；整批入口刷新今日列表。'),
  card('检查任务资格','已完成、已加黑或不可重试终态跳过；指定重测先重置为待处理。'),
  card('Google Play 页面预检','先看页面无包；再看日本包规则、广告/内购标识、地区与设备限制。'),
  card('明确加黑条件 → 专用接口','仅内购无广告，或满足日本包规则：写具体理由，a2_open=false，刷新缓存并回读。','red'),
  card('页面未知 / Google 登录 → 人工检查','页面信息不足时重开复检一次；Google登录需确认游客/跳过入口，仅回填Asana，不自动后台加黑。','amber'),
  card('下载安装与第三方兜底','优先Play；默认第三方 Aptoide → APKPure。APKCombo默认自动兜底暂停，按所选策略执行。'),
  card('确认下载结果，后台安装继续监控','本机不能下载且启用渠道均确认无包 → 全网无包，暂不适配；网络/解析失败不等于无包。','amber'),
  card('启动观察与清理','检查崩溃、进程退出和登录阻挡；正常或可复检任务进入聚合队列。预检结束确认停止应用。'),
  card('设备分支','G99可复核历史安装失败、启动失败及闪退任务；普通设备按自身可执行状态筛选。','neutral'),
 ]),
 dict(n='02',title='插件检测 · APK补查',color=TEAL,kicker='先看本轮日志，再按缺项补查',cards=[
  card('任务开始即建结构化报告','绑定包名、任务、AppID与实际加载规则版本；开始阶段耗时和进程监控。','teal'),
  card('设备体检与注入准备','核对设备/网络、安装与位数；写配置、推送配置并执行注入准备，确认当前UID。','teal'),
  card('启动前开启目标 UID 原始日志','固定设备和包归属；清理旧检测窗口，开始采集后启动应用。检测与回放期间持续记录。','green'),
  card('监听插件检测与运行状态','提取主聚合、归因、广告位、Key、Activity；同时检查崩溃、异常退出及日志完整性。','teal'),
  card('按缺项读取设备缓存 / 配置','AdMob、TopOn、MAX及Firebase等按各自条件触发；候选与已确认参数分开。','teal'),
  card('APK查询必要信息 · 独立展开','① Manifest：包归属、初始化组件、启动入口\n② DEX / 资源：SDK调用、初始化实参、广告配置\n③ 受支持的.so：JNI实参→字段→SDK构造/加载\n④ 核对AppID、类型和运行期拒绝，仅补可靠缺项','teal',tag='本轮展开重点'),
  card('按平台及字段核验来源','TradPlus明确但缺ID时进入类型调用链补查；AF查格式及真实初始化来源；必要时补查Activity。','teal'),
  card('有界复检与晚到结果核对','需要时重启复检；判失败前再查本轮日志/归档。解析不支持或中断记“未完成”，不能当作没有广告。','amber'),
 ]),
 dict(n='03',title='规则校验 · 接口 · 回放',color=BLUE,kicker='参数可靠，后台生效，才进入回放',cards=[
  card('先检查环境、归属与证据冲突','崩溃、日志不完整、阻挡弹窗或类型/归属冲突先分流；不从空参数反推白包。'),
  card('归因及空聚合分流','明确归因不含Adjust或AppsFlyer → 对应暂不适配；混合归因按已有允许规则处理。'),
  card('缺主聚合且无有效线索，再查下载量','排除其他阻断后：低于当前18万阈值 → 疑似白包；达到阈值 → 聚合为空并列Xw。查不到不判白包。','amber'),
  card('检查Activity、广告ID和必要Key','候选/格式错误不得当有效Key提交；TradPlus解析未完成时不直接按“无ID”回填。'),
  card('正常路径：先回填 Asana 字段','保存本轮识别字段、来源和策略；不是提前宣布适配成功。'),
  card('仅缺AF且其他条件合格 → 专用试播','允许空AF提交后验证；错误字符串不能作为有效AF Key。展示成功也不代表AF归因有效。','amber'),
  card('接口提交后台适配参数','提交聚合类型、广告位、Activity及适用的Key/归因等；保存提交快照和接口回执。'),
  card('刷新A2包缓存 → 列表接口回读','核对实际保存字段与本次提交一致；回读/缓存未确认时不进入回放，记录待补步骤。'),
  card('后台确认后，重启并验证聚合回放','关联当前包、进程、ID与session；分别检查加载、展示开始和真实展示回调。'),
  card('候选ID有界轮换；失败前核对归档','按原因限制次数和总耗时。SDK不兼容、加载模式错误等明确证据提前分流，不无限重启。','amber'),
 ]),
 dict(n='04',title='结果同步 · 清理 · 续接',color=GREEN,kicker='按分支执行同步，保留每种广告的真实结果',cards=[
  card('分别记录插屏与激励结果','真实展示才确认成功；符合单类型通过规则时可计为聚合通过，另一类型仍保留未验证/失败。','green'),
  card('确认清理当前应用与监听','检查目标进程是否停止；清理未确认不得直接作为正常收尾继续。设备或网络环境异常可暂停队列。','green'),
  card('成功路径的同步顺序','确认清理 → 保存成功报告 → 写Google表格结果 → 写Asana成功评论；聚合通过不等于动作适配通过。','green'),
  card('后台业务终态按对应接口处理','按原因写备注、保留或清理参数；加黑另写具体理由并关闭A2；Google登录人工检查只写Asana。','amber'),
  card('Asana：字段、现象与本轮结论','描述和状态评论保存对应事实；人工检查写“具体现象＋人工检查”，历史记录保留。','green'),
  card('Google表格：定位当天聚合记录','按包名＋负责人＋聚合日期匹配唯一行，再写结果与备注；不误写历史行或动作字段。同步失败单独记录。','green'),
  card('队列与断点收尾','更新进度/结果；符合条件继续下一包；可恢复步骤保存断点，严重基础设施异常安全停止。','green'),
 ]),
 dict(n='05',title='日志归档 · 可选共享',color=TEAL,kicker='日志贯穿执行；这里是落盘与样本汇集',cards=[
  card('结构化报告贯穿整轮任务','记录规则版本、字段来源、阶段耗时、重试、运行异常、提交/回读状态及分类型回放结果。','teal'),
  card('原始Logcat独立于界面过滤','从取得目标UID且启动检测前，采集到报告结束；固定设备，保留中断、缺口和截断状态。','teal'),
  card('按日期与执行记录关联保存','报告：automation_reports/<日期>/*.json\n原始日志：automation_logs/<日期>/*.logcat.log','teal'),
  card('保留策略与完整性','默认原始日志保留14天；单轮20MiB，总量1GiB。中断最多限次恢复；恢复不代表缺口已补齐。','teal'),
  card('可选：局域网日志接收端','默认关闭；启用后任务结束异步压缩上传报告＋UID日志，失败保留缓存并退避重试，不阻塞适配。','amber',tag='启用后执行'),
  card('共享范围与接收去重','按客户端＋执行标识去重。APK、截图和配置快照当前不随日志自动上传；本机日志仍保留。','teal'),
  card('为复盘保留可追溯样本','完整、部分及缺失日志分别标记；原始证据与规则输出关联，不能用检测结论冒充人工真值。','teal'),
 ]),
 dict(n='06',title='定期复盘 · 规则闭环',color=AMBER,kicker='已有诊断能力；复盘按人工计划触发',cards=[
  card('人工定期触发复盘','可安排每日看新增异常、每周看趋势；当前没有内置自动定时复盘，本图不代表已创建定时任务。','amber',tag='人工触发'),
  card('读取近期报告与对应原始日志','使用“查看近7天异常”或诊断CLI，定位无效重试、采集中断、超时、旧结果反转及证据缺失。','amber'),
  card('交叉核对各系统与实际展示','日志/报告 ↔ Asana最新结果 ↔ 必要的后台回读 ↔ Google表格，定位遗漏、误判和同步差异。','amber'),
  card('区分问题归属，再提炼共性','工具提取/流程问题、注入插件问题、应用/SDK问题、网络/设备问题分别分析；先确认可复现证据。','amber'),
  card('新旧规则对照同一批保存样本','比较参数覆盖、误判纠正、冲突与耗时；准确率需要独立人工标签，不能仅看提取数量。','amber'),
  card('正反例回归 → 迭代文档与版本','保留真实APK/日志正例及破坏调用链等反例；通过测试后记录变更与验证边界。','amber'),
  card('加载新版本 → 下一批实机验证','按报告中的实际运行版本比较效果，确认提取、提交、回放整条链路，再进入下一轮复盘。','green'),
 ]),
]

# Explicit tags distinguish alternate paths from mandatory stages.
PANELS[0]['cards'][3]['tag']='条件分支：命中后终止本包适配'
PANELS[0]['cards'][4]['tag']='条件分支：仍需人工确认时'
PANELS[0]['cards'][8]['tag']='设备规则说明'
PANELS[2]['cards'][4]['tag']='正常提交路径'
PANELS[2]['cards'][5]['tag']='独立的空AF试播路径'
PANELS[3]['cards'][2]['tag']='成功结果路径'
PANELS[3]['cards'][3]['tag']='其他业务结果路径'
CW=980; PAD=30; GAP=20
TITLE_SIZE=34; BODY_SIZE=29
COLORS={'blue':('#f1f6ff','#b9d0fb',BLUE),'teal':('#edf9fa','#a6d6dc',TEAL),
        'green':('#edf8f2','#a4d5ba',GREEN),'amber':('#fff8eb','#e8cd97',AMBER),
        'red':('#fff1f1','#e5b2b2',RED),'neutral':('#f4f6f8','#cbd3de',MUTED)}
def layout(panel):
    entries=[]
    for c in panel['cards']:
        tw=CW-2*PAD-46
        tr=wrap(c['title'],TITLE_SIZE,tw,True)
        br=wrap(c['body'],BODY_SIZE,tw)
        tagh=40 if c.get('tag') else 0
        h=24+tagh+len(tr)*46+12+len(br)*40+22
        entries.append((c,tr,br,h))
    return entries, 165+sum(e[3] for e in entries)+(len(entries)-1)*GAP+34
layouts={p['n']:layout(p) for p in PANELS}
RH1=max(layouts[n][1] for n in ('01','02','03'))
RH2=max(layouts[n][1] for n in ('04','05','06'))
TOP=390; ROW2=TOP+RH1+220; H=ROW2+RH2+150
img=Image.new('RGB',(W,H),BG); draw=ImageDraw.Draw(img)
svg=[f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
     f'<rect width="{W}" height="{H}" fill="{BG}"/>']
texts=[]
def rect(x,y,w,h,fill,stroke=None,r=20,sw=2):
    draw.rounded_rectangle((x,y,x+w,y+h),radius=r,fill=fill,outline=stroke,width=sw)
    svg.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{fill}" stroke="{stroke or "none"}" stroke-width="{sw}"/>')
def text(x,y,s,size=BODY_SIZE,color=INK,bold=False):
    draw.text((x,y),s,font=font(size,bold),fill=color,anchor='lt')
    family='STHeiti, Heiti SC, Arial Unicode MS, sans-serif' if bold else 'Arial Unicode MS, STHeiti, sans-serif'
    svg.append(f'<text x="{x}" y="{y}" font-family="{family}" font-size="{size}" font-weight="{700 if bold else 400}" fill="{color}" dominant-baseline="text-before-edge">{escape(s)}</text>')
    texts.append(s)
def line(points,color='#7b8fa8',width=4,dash=False,arrow=False):
    if dash:
        for a,b in zip(points,points[1:]):
            dx,dy=b[0]-a[0],b[1]-a[1];length=math.hypot(dx,dy)
            for t in range(0,int(length),22):
                q=min(t+12,length)
                draw.line([(a[0]+dx*t/length,a[1]+dy*t/length),(a[0]+dx*q/length,a[1]+dy*q/length)],fill=color,width=width)
    else:draw.line(points,fill=color,width=width,joint='curve')
    pts=' '.join(f'{x},{y}' for x,y in points)
    svg.append(f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="{width}" stroke-linejoin="round"'+(' stroke-dasharray="12 10"' if dash else '')+'/>')
    if arrow:
        a,b=points[-2],points[-1];ang=math.atan2(b[1]-a[1],b[0]-a[0]);z=15
        tri=[b,(b[0]-z*math.cos(ang-.55),b[1]-z*math.sin(ang-.55)),(b[0]-z*math.cos(ang+.55),b[1]-z*math.sin(ang+.55))]
        draw.polygon(tri,fill=color)
        svg.append('<polygon points="'+' '.join(f'{x},{y}' for x,y in tri)+f'" fill="{color}"/>')

text(90,57,'APK Tool 自动聚合适配 · 完整工作流',74,INK,True)
text(94,157,'APK补查 / 接口提交与回读 / 各系统同步 / 原始日志归档 / 定期复盘闭环',36,MUTED)
text(94,217,'依据源码 v63 · 2026.10.30    实际运行版本以每轮报告为准',31,MUTED)
rect(2280,205,284,55,'#e4f4ec',r=15);text(2300,216,'实线：阶段顺序',27,GREEN,True)
rect(2592,205,618,55,'#fff0d6',r=15);text(2612,216,'虚线：条件分支 / 复盘反馈',27,AMBER,True)
# The path is intentionally serpentine: 01→02→03, then 04→05→06.
positions={'01':(90,TOP),'02':(1160,TOP),'03':(2230,TOP),
           '04':(2230,ROW2),'05':(1160,ROW2),'06':(90,ROW2)}
boxes={}
for p in PANELS:
    x,y=positions[p['n']]; entries,_=layouts[p['n']]; height=RH1 if p['n'] in ('01','02','03') else RH2
    rect(x,y,CW,height,'#ffffff','#d9e2ef',28)
    rect(x+1,y+1,CW-2,132,p['color'],r=26,sw=0)
    # White strip removes rounding at the header's lower corners.
    draw.rectangle((x+1,y+85,x+CW-1,y+133),fill=p['color'])
    svg.append(f'<rect x="{x+1}" y="{y+85}" width="{CW-2}" height="48" fill="{p["color"]}"/>')
    text(x+26,y+22,p['n'],51,'#ffffff',True)
    text(x+121,y+24,p['title'],43,'#ffffff',True)
    text(x+28,y+85,p['kicker'],27,'#f1f7ff')
    cy=y+158
    panel_boxes=[]
    for index,(c,tr,br,ch) in enumerate(entries):
        fill,stroke,accent=COLORS[c['tone']]
        rect(x+PAD,cy,CW-2*PAD,ch,fill,stroke,18)
        draw.rounded_rectangle((x+PAD,cy+15,x+PAD+6,cy+ch-15),radius=3,fill=accent)
        svg.append(f'<rect x="{x+PAD}" y="{cy+15}" width="6" height="{ch-30}" rx="3" fill="{accent}"/>')
        tx=x+PAD+23;ty=cy+21
        if c.get('tag'):
            text(tx,ty,c['tag'],25,accent,True);ty+=40
        for row in tr:text(tx,ty,row,TITLE_SIZE,accent,True);ty+=46
        ty+=12
        for row in br:text(tx,ty,row,BODY_SIZE,INK);ty+=40
        assert ty<=cy+ch, (p['n'],c['title'],'overflow')
        boxes[c['title']]=(x+PAD,cy,CW-2*PAD,ch)
        panel_boxes.append((cy,ch))
        cy+=ch+GAP
    assert cy-GAP<=y+height-20,(p['n'],'panel overflow')
    seq={'01':[(0,1),(1,2),(2,3),(5,6),(6,7)],
         '03':[(0,1),(1,2),(2,3),(3,4),(5,6),(6,7),(7,8),(8,9)],
         '04':[(0,1),(1,2)],
         '05':[(0,1),(1,2),(2,3),(4,5),(5,6)]}.get(p['n'],[(i,i+1) for i in range(len(entries)-1)])
    def adjacent(a,b,dashed=False):
        ya,ha=panel_boxes[a];yb,hb=panel_boxes[b]
        line([(x+CW/2,ya+ha+2),(x+CW/2,yb-2)],'#9eafc2',3,dash=dashed,arrow=True)
    def bypass(a,b,left=False,dashed=False,color='#7b8fa8'):
        ya,ha=panel_boxes[a];yb,hb=panel_boxes[b]
        side=x+16 if left else x+CW-16
        line([(x+CW/2,ya+ha+5),(side,ya+ha+5),(side,yb-7),(x+CW/2,yb-7),(x+CW/2,yb-2)],color,3,dash=dashed,arrow=True)
    for a,b in seq:adjacent(a,b)
    if p['n']=='01':
        bypass(2,5,color=BLUE)
        ya,ha=panel_boxes[2];yb,hb=panel_boxes[4]
        line([(x+PAD,ya+ha/2),(x+16,ya+ha/2),(x+16,yb+hb/2),(x+PAD-2,yb+hb/2)],AMBER,3,dash=True,arrow=True)
    elif p['n']=='03':
        bypass(4,6,color=BLUE)
        ya,ha=panel_boxes[3];yb,hb=panel_boxes[5]
        line([(x+PAD,ya+ha/2),(x+16,ya+ha/2),(x+16,yb+hb/2),(x+PAD-2,yb+hb/2)],AMBER,3,dash=True,arrow=True)
    elif p['n']=='04':
        bypass(2,6,color=GREEN)
        ya,ha=panel_boxes[1];yb,hb=panel_boxes[3]
        line([(x+PAD,ya+ha/2),(x+16,ya+ha/2),(x+16,yb+hb/2),(x+PAD-2,yb+hb/2)],AMBER,3,dash=True,arrow=True)
    elif p['n']=='05':
        bypass(3,6,color=TEAL)
        adjacent(3,4,dashed=True)
# Header-to-header directional links.
for a,b in [('01','02'),('02','03')]:
    x,y=positions[a];xx,yy=positions[b]
    line([(x+CW+9,y+65),(xx-12,yy+65)],BLUE,7,arrow=True)
x,y=positions['03'];xx,yy=positions['04']
line([(x+CW/2,y+RH1+8),(xx+CW/2,yy-17)],GREEN,7,arrow=True)
for a,b in [('04','05'),('05','06')]:
    x,y=positions[a];xx,yy=positions[b]
    line([(x-10,y+65),(xx+CW+12,yy+65)],TEAL if a=='04' else AMBER,7,arrow=True)
# Continuous logging ribbon between the two rows.
ry=TOP+RH1+46
rect(90,ry,2025,123,'#e7f5f5','#a8d5d8',20)
text(118,ry+17,'日志贯穿执行：建报告 → 启动前采集 → 检测 / 回放 → 任务结束归档',31,TEAL,True)
text(118,ry+66,'身份、版本、阶段耗时、异常、参数来源、接口回执、展示证据与缺口均保留关联。',28,MUTED)
# Review feedback loop, entirely outside the cards.
x,y=positions['06']; destx,desty=positions['02']
line([(x,y+290),(35,y+290),(35,318),(destx+CW/2,318),(destx+CW/2,desty-16)],GREEN,4,dash=True,arrow=True)
rect(355,288,1190,58,BG,r=0,sw=0)
text(375,301,'复盘 → 规则修复 → 回归验证 → 加载新版本 → 下一批实机验证',30,GREEN,True)
fy=H-103
text(91,fy,'阅读顺序：①→②→③ ↓ ④→⑤→⑥；②③④持续产生日志，⑥形成迭代反馈。',30,INK,True)
text(91,fy+48,'同列按条件执行，分支卡并非全部必经。复盘人工触发，日志共享默认关闭；聚合通过不代表动作完成。',27,MUTED)
svg.append('</svg>')
(OUT/'auto_adaptation_v63_full.svg').write_text('\n'.join(svg),encoding='utf-8')
img.save(OUT/'auto_adaptation_v63_full.png',optimize=True)
# Extra detail panels are independent exports from this deterministic source.
for key,name in [('02','apk_detection_detail'),('03','submit_replay_detail'),('06','log_review_detail')]:
    x,y=positions[key]; hh=RH1 if key in ('02','03') else RH2
    img.crop((x,y,x+CW,y+hh)).save(OUT/(name+'.png'),optimize=True)
preview=img.copy();preview.thumbnail((1200,2100));preview.save(OUT/'preview.png')
(OUT/'content_manifest.json').write_text(json.dumps({'source_rule':'v63','canvas':[W,H],
    'retention':{'days':14,'per_run_mib':20,'total_gib':1},
    'review_trigger':'manual_not_scheduled','log_share_default':'off',
    'panels':PANELS,'text_blocks':len(texts),'layout_checks_passed':True},ensure_ascii=False,indent=2))
print(json.dumps({'png':str(OUT/'auto_adaptation_v63_full.png'),'svg':str(OUT/'auto_adaptation_v63_full.svg'),
                  'size':[W,H],'row_heights':[RH1,RH2],'text_blocks':len(texts)},ensure_ascii=False))
