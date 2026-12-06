"""The discoverable input for the same live drafts the owner edits in the workbench."""
from .live_strategy_spec import LEG_FIELDS, LOSS_FIELDS, TEMPLATE_ID
from .custom_live_strategy import CUSTOM_ID, LIMITS, NUMBER


LIVE_ID = {"type": "string", "pattern": "^ls-[a-f0-9]{32}$"}
ACCOUNT_ID = {"type": "string", "pattern": "^ac-[a-f0-9]{32}$"}
CREDENTIAL_ID = {"type": "string", "pattern": "^ak-[a-f0-9]{32}$"}
GENERATION = {"type": "integer", "minimum": 1, "maximum": 9007199254740991}
AMOUNT = {"type": "string", "pattern": r"^(?:|(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?)$",
          "description": "所有者给出的十进制 USDT 金额，最多八位小数。尚未配置的金额可留空。"}
VENUES = [leg["venue"] for leg in LEG_FIELDS]
SAVED_REQUEST = {"type": "string", "pattern": "^[A-Za-z0-9_-]{12,80}$",
                 "description": "每次新保存使用新标识。回复丢失时可凭原标识查询回执，或原样重提同一内容。"}


def record(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def leg_schema(leg):
    schema = record({"venue": {"const": leg["venue"]}, "product": {"const": leg["product"]},
                     "symbol": {"const": leg["symbol"]}, "accountId": {**ACCOUNT_ID, "type": ["string", "null"]},
                     "credentialId": {**CREDENTIAL_ID, "type": ["string", "null"]},
                     "generation": {**GENERATION, "type": ["integer", "null"]}}, ("venue",))
    schema["if"] = {"properties": {"credentialId": {"type": "string"}}, "required": ["credentialId"]}
    schema["then"] = {"properties": {"accountId": ACCOUNT_ID, "generation": GENERATION}, "required": ["accountId", "generation"]}
    schema["else"] = {"properties": {"generation": {"type": "null"}}}
    return schema


LEG = {"oneOf": [leg_schema(leg) for leg in LEG_FIELDS],
       "description": "可省略账户引用，工作台会沿用此市场唯一适用的已存凭据。需要在多组凭据间选择时，可从账户目录指定账户、凭据和版本。"}

LIVE_DRAFT = record({
    "name": {"type": "string", "minLength": 1, "maxLength": 64},
    "templateId": {"const": TEMPLATE_ID},
    "requestId": SAVED_REQUEST,
    "revision": {**GENERATION, "description": "编辑时复制 get_live_strategy 返回的当前 revision。创建时省略。"},
    "source": {**record({"id": LIVE_ID, "revision": GENERATION}, ("id", "revision")),
               "description": "换用凭据时，引用原策略已确认的版本，沿用同一账户、市场与额度，由本人重新确认。"},
    "legs": {"type": "array", "maxItems": len(LEG_FIELDS), "items": LEG},
    "settings": record({
        "buyOn": {"type": "array", "items": {"enum": VENUES}, "uniqueItems": True, "maxItems": len(VENUES),
                  "description": "本人授权的买入方向。每条腿的市场以模板返回的组合为准。"},
        "totalCapitalUsdt": {**AMOUNT, "description": "可选策略总额度。省略或空字符串表示不设总上限。"},
        "maxLegUsdt": {**AMOUNT, "description": "每条腿的上限，实际可用范围见模板的 minLegUsdt、maxLegUsdt。"},
        "hedgeFloorBp": {"type":"string", "pattern":r"^(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,8})?$",
                         "description":"跨所补腿最低净价差，单位 BP。新建时默认 10，编辑时省略沿用已存值。"},
        "quoteByVenue": {**record({venue: AMOUNT for venue in VENUES}),
                         "description": "各交易所额度分别选填。省略或留空表示该所不限，仍受实际可用余额和每腿上限约束。"},
        "riskLimits": {**record({name: AMOUNT for name in LOSS_FIELDS}),
                       "description": "首次准备由本人填写单轮与每日亏损上限。"}
    })
}, ("name", "templateId", "requestId"))

OLD_DRAFT = LIVE_DRAFT
PAIR_LEG = record({"marketId":{"type":"string","description":"list_live_markets 返回的精确 id。首条是首腿，第二条在首腿成交后配平。"},
    "side":{"enum":["BUY","SELL"]},"accountId":{**ACCOUNT_ID,"type":["string","null"]},
    "credentialId":{**CREDENTIAL_ID,"type":["string","null"]},"generation":{**GENERATION,"type":["integer","null"]},
    "venue":{"type":"string"},"product":{"enum":["SPOT","PERPETUAL"]},"symbol":{"type":"string"}},("marketId","side"))
QUANTITY = {"type":"string","pattern":"^(?:|"+NUMBER+")$"}
BP = {"type":"string","pattern":"^(?:|-?"+NUMBER+")$","description":"扣除交易费用后的净价差，单位 BP。"}
PAIR_SETTINGS = record({
    "executionMode":{"enum":["","ONE_SHOT","CONTINUOUS"],"description":"ONE_SHOT 只允许本次确认的一组开仓。"},
    "sizing":{"oneOf":[record({"mode":{"const":""}}),record({"mode":{"const":"EQUAL_NOTIONAL"},"firstNotionalUsdt":QUANTITY},("mode",)),
                       record({"mode":{"const":"QUANTITY_RATIO"},"firstQuantity":QUANTITY,
                               "secondPerFirst":{**QUANTITY,"description":"首腿每实际成交一单位对应的补腿数量。"}},("mode",))]},
    "entry":{"oneOf":[record({"mode":{"const":""}}),record({"mode":{"const":"FIXED_BP"},"minNetBp":BP},("mode",)),
                      record({"mode":{"const":"INVENTORY_BP"},"minNetBp":BP,"maxNetBp":BP,
                              "targetFirstShare":{**QUANTITY,"description":"按成交后库存估值计算的首腿目标占比，介于 0 与 1。"}},("mode",))]},
    "hedge":record({"minNetBp":BP}),"limits":record({k:QUANTITY for k in LIMITS}),
    "recovery":record({"mode":{"const":"WAIT_OR_FLATTEN_AT_BREAKEVEN","description":"补腿条件不成立时等待；原腿可覆盖实际费用回本时按原范围反向平回。"}})})
PAIR_DRAFT = record({k:OLD_DRAFT['properties'][k] for k in ('name','revision','requestId')} | {
    "templateId":{"const":CUSTOM_ID},"legs":{"type":"array","maxItems":2,"items":PAIR_LEG},"settings":PAIR_SETTINGS,
    "origin":record({"kind":{"const":"MONITOR"},"id":{"type":"string","pattern":"^m-[a-f0-9]{32}$"},
                     "version":GENERATION},("kind","id","version"))},("name","templateId","requestId"))
# Keep common fields discoverable for older clients that inspect properties directly.
LIVE_DRAFT = {"type":"object","properties":{**OLD_DRAFT["properties"],"templateId":{"enum":[TEMPLATE_ID,CUSTOM_ID]},
              "origin":PAIR_DRAFT["properties"]["origin"]},"oneOf":[OLD_DRAFT,PAIR_DRAFT]}
LIVE_DRAFT['properties']['settings'] = {"type":"object","properties": {**OLD_DRAFT['properties']['settings']['properties'],**PAIR_SETTINGS['properties']}}
LIVE_DRAFT['properties']['legs'] = {"type":"array","maxItems":2,"items":{"anyOf":[LEG,PAIR_LEG]}}
