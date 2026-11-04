from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from topon_apk import event_type_map,supplement_topon_apk
from automation_adaptation import build_aggregation_assessment,detection_field_issue

class MappingDex:
    def __init__(self):
        self.units=[0x001a,1,0x3070,10,0x43,0x000c,0x021a,2,0x2071,11,0x20,0x020a,0x0238,5,0x0362,0,0x0311,0x000e]
        self.names={1:'tpAdUnitId',2:'nSyntheticUnit',3:'INTERSTITIAL'}
    def instructions(self,_):return self.units,5,2,0
    def check_time(self):pass
    def string(self,i):return self.names[i]
    def method(self,i):
        if i==10:return ('Lpub/Mapper;','read',('Ljava/lang/Object;','Ljava/lang/String;'),'Ljava/lang/String;')
        return ('Lkotlin/jvm/internal/Intrinsics;','areEqual',('Ljava/lang/Object;','Ljava/lang/Object;'),'Z')
    def u32(self,off):return 100 if off==84 else 3
    def u16(self,off):return 1
    def type(self,i):return 'Lpub/Type;'

def test_structural_type_mapping_uses_id_equality_true_return():
    d=MappingDex();rows=event_type_map(d,0,{'Lpub/Type;':'Ljava/lang/Enum;'})
    assert [(r['value'],r['field']) for r in rows]==[('nSyntheticUnit','插屏聚合id')]
    d.names[3]='REWARD_VIDEO';assert event_type_map(d,0,{'Lpub/Type;':'Ljava/lang/Enum;'})[0]['field']=='激励视频聚合id'

@pytest.mark.parametrize('change',['source','return','inverted','branch','not-enum','other-register','overwritten'])
def test_incomplete_or_wrong_mapping_never_yields_typed_id(change):
    d=MappingDex();parents={'Lpub/Type;':'Ljava/lang/Enum;'}
    if change=='source':d.names[1]='networkPlacement'
    elif change=='return':d.units[16]=0x0211
    elif change=='inverted':d.units[12]=0x0239
    elif change=='branch':d.units[13]=4
    elif change=='not-enum':parents={}
    elif change=='other-register':d.units[10]=0x21
    else:d.units[6:6]=[0x0012]
    assert not event_type_map(d,0,parents)

@pytest.mark.parametrize('change',[{}, {'_runtime_code':'X'}, {'_autodetector_report_complete':False}, {'_topon_sdk_candidate':False}, {'_aggregation_evidence_conflict':'X'}, {'最终判断':'AdMob聚合'}, {'插屏聚合id':'inter','激励视频聚合id':'reward'}])
def test_missing_scope_other_platform_and_complete_detection_do_not_read(change):
    f={'最终判断':'','_topon_sdk_candidate':True,'_autodetector_report_complete':True}
    if change:f['_topon_config_scope']={'uid':'10001','package':'com.demo','app_id':'app-id'}
    f.update(change);run=Mock(side_effect=AssertionError('unneeded ADB'))
    supplement_topon_apk(f,'adb','10001',manifest_reader=Mock(),runner=run);run.assert_not_called()

def test_type_mapping_candidates_cannot_auto_submit_or_become_white():
    f={'最终判断':'TopOn聚合（APK初始化与广告类型映射候选，待验证）','_topon_apk_pending_validation':True,'_topon_sdk_candidate':True,'插屏聚合id':'nSyntheticUnit','初始Activity':'com.demo.Main','归因平台':'Adjust'}
    a=build_aggregation_assessment(f)
    assert not a['auto_submit'] and '候选' in a['method']
    assert detection_field_issue(f)[0]=='AGGREGATION_NOT_CONFIRMED'
