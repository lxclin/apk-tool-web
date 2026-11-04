"""Typed plugin callbacks. Never search arbitrary error text for success."""
import re

from ad_unit_validation import normalize_ad_unit_id

_THREAD = re.compile(r'^(?:\d{4}-)?\d{2}-\d{2}\s+\S+\s+\d+\s+\d+\s+[VDIWEF]\s+\[ZG:[DIWE]\]\s*:\s*')
_STUDIO = re.compile(r'^\d{4}-\d{2}-\d{2}\s+\S+\s+\d+-\d+\s+\[ZG:[DIWE]\]\s+[\w.]+\s+[VDIWEF]\s+')
_CALL = re.compile(r'^ZGSDK\.scheduledAds: (onAdLoaded|onAdDisplayed|onAdRevenuePaid|onAdHidden|onAdRewarded) unifiedAd = (\w+)\{([^{}\r\n]*)\}(?: networkName = [^\r\n]*)?$')
_PLATFORMS = {'LevelPlayUnifiedAd':'LEVEL_PLAY', 'IronSourceUnifiedAd':'IRON_SOURCE',
              'MaxUnifiedAd':'MAX', 'AdMobUnifiedAd':'ADMOB', 'TopOnUnifiedAd':'TOPON',
              'TradPlusUnifiedAd':'TRADPLUS', 'FyberUnifiedAd':'FYBER'}
_FORMATS = {'INTER':'interstitial', 'INTERSTITIAL':'interstitial', 'INTER_VIDEO':'interstitial',
            'REWARD':'reward', 'REWARDED':'reward', 'REWARD_VIDEO':'reward', 'REWARDED_VIDEO':'reward'}
_VALUE = r"['\"]?([A-Za-z0-9_./-]+)['\"]?"


def _fields(payload, names):
    return re.findall(r'(?:^|[, =]+)(?:' + names + r')\s*[:=]\s*' + _VALUE + r'(?=,|\s|$)', payload)


def parse_unified_callback(line):
    """Only fixed scheduledAds callbacks with a consistent unit and format."""
    body = _THREAD.sub('', str(line).strip(), count=1)
    body = _STUDIO.sub('', body, count=1)
    m = _CALL.fullmatch(body)
    if not m or m[2] not in _PLATFORMS:
        return None
    payload = m[3]
    # Nested/quoted diagnostic objects and failure messages are not callbacks.
    if any(word in payload for word in ('errorMessage', 'Exception', 'AutoDetector', 'mDetector')):
        return None
    units = {normalize_ad_unit_id(v) for v in _fields(payload, 'adUnitId|mediationAdUnitId') if v != 'null'}
    raw_kinds = _fields(payload, 'adType|adFormat')
    kinds = {_FORMATS.get(v.upper()) for v in raw_kinds if v != 'null'}
    if len(units) != 1 or '' in units or len(kinds) != 1 or None in kinds:
        return None
    platform = _PLATFORMS[m[2]]
    explicit = _fields(payload, 'mediationPlatform')
    aliases = {'LEVELPLAY':'LEVEL_PLAY', 'IRONSOURCE':'IRON_SOURCE', 'APPLOVIN':'MAX', 'ANYTHINK':'TOPON'}
    if any(aliases.get(v.upper(), v.upper()) != platform for v in explicit):
        return None
    status = {'onAdLoaded':'load_success', 'onAdDisplayed':'display_success',
              'onAdRevenuePaid':'revenue', 'onAdHidden':'closed', 'onAdRewarded':'rewarded'}[m[1]]
    auction = set(_fields(payload, 'auctionId')) - {'null'}
    ad_ids = set(_fields(payload, 'adId')) - {'null'}
    return {'platform':platform, 'status':status, 'adType':next(iter(kinds)),
            'adUnitId':next(iter(units)), 'source':'typed unified callback',
            'auction_id':next(iter(auction)) if len(auction) == 1 else '',
            'ad_id':next(iter(ad_ids)) if len(ad_ids) == 1 else ''}
