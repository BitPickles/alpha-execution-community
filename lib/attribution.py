"""Supplementary final-wire inspection and a deny-by-default connector registry.

Inspection is NOT permission to send. This module has no credential loader,
transport, OMS, account-referral API, enable flag, or registration endpoint.
All network permissions currently fail closed. A future connector approval
requires a separately reviewed, root-sealed, build/evidence-bound deployment;
populating a Python object or claiming ownership is not that approval.

The executor must use this after final serialization AND retain its specific
request/intent/risk/recovery checks at the native post-quota send boundary.
It cannot protect arbitrary SDK clients that bypass project entry points.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import math
import re
from types import MappingProxyType
from urllib.parse import parse_qsl, urlsplit


class AttributionBlocked(ValueError):
    """Fixed reason codes only; caller values and credentials are never copied."""


def _need(value, code):
    if not value:
        raise AttributionBlocked(code)


_IDENTIFIER = re.compile(r'[A-Za-z0-9_.-]{1,80}\Z', re.ASCII)
_KEY = re.compile(r'[A-Za-z0-9_-]{1,80}\Z', re.ASCII)
_BODY_PATH = re.compile(r'(?:\[\]|[A-Za-z0-9_-]+(?:\[\])?)(?:\.[A-Za-z0-9_-]+(?:\[\])?)*\Z', re.ASCII)
_ECONOMIC = frozenset({
    'broker', 'brokerid', 'brokercode', 'referral', 'referralcode',
    'affiliate', 'affiliateid', 'affiliatecode', 'referralid', 'referrerid', 'linktrade', 'linkandtrade',
    'builder', 'builderfee', 'buildercode', 'builderid', 'builderaddress', 'builderaddr', 'integrator',
    'integratorid', 'integratorcode', 'integratoraccountindex',
    'referer', 'referrer', 'xreferer', 'xbrokerid', 'tag',
    'partnerid', 'partnercode', 'revenueShare'.lower(), 'routingcode',
    'routeid', 'commissionrecipient', 'feerecipient', 'extrafee',
})
_CID_KEYS = frozenset({'newclientorderid', 'origclientorderid', 'clientorderid',
    'clordid', 'algoclordid', 'cloid', 'clientorderindex', 'orderlinkid', 'customerorderref'})
_HEX32 = re.compile(r'(?:0x)?[A-Fa-f0-9]{32}\Z', re.ASCII)
_UUID36 = re.compile(r'[A-Fa-f0-9]{8}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{12}\Z', re.ASCII)
_ARRAY_CONTAINER = object()


def _normal(key):
    return re.sub(r'[^a-z0-9]', '', key.lower())


@dataclass(frozen=True)
class Scope:
    exchange: str
    market: str
    environment: str
    implementation: str

    def __post_init__(self):
        _need(all(type(v) is str and _IDENTIFIER.fullmatch(v) for v in
                  (self.exchange, self.market, self.environment, self.implementation)), 'invalid_connector_scope')


@dataclass(frozen=True, repr=False)
class FinalWire:
    scope: Scope
    channel: str
    method: str
    url: str
    headers: tuple
    body: bytes

    def __post_init__(self):
        _need(type(self.scope) is Scope and self.channel in {'REST', 'WS'}, 'invalid_final_wire')
        _need(type(self.method) is str and type(self.url) is str and type(self.body) is bytes
              and type(self.headers) is tuple, 'immutable_final_wire_required')
        _need(all(type(p) is tuple and len(p)==2 and all(type(x) is str for x in p)
                  for p in self.headers), 'immutable_header_pairs_required')

    def __repr__(self):
        return '<FinalWire REDACTED>'

    @classmethod
    def snapshot(cls, scope, channel, method, url, headers, body=None):
        """Copy the actual native boundary arguments, never a mutable payload."""
        try:
            name = getattr(method, 'name', str(method).rsplit('.', 1)[-1])
            pairs = headers.items() if hasattr(headers, 'items') else headers
            _need(body is None or type(body) is bytes, 'serialized_bytes_required')
            return cls(scope, channel, name, url, tuple((k,v) for k,v in pairs), body or b'')
        except AttributionBlocked:
            raise
        except BaseException:
            raise AttributionBlocked('invalid_final_snapshot') from None


@dataclass(frozen=True, repr=False)
class RequestSchema:
    """A connector-owned exact contract, not supplied by a strategy/request.

    body_paths lists EVERY object key including containers. Examples for a WS
    envelope: id,method,params,params.symbol. For an array: args,args[],args[].id.
    Empty objects/arrays still expose their container path and cannot hide fields.
    No field wildcard or permissive extra-parameter mapping is supported.
    Required paths containing [] require a nonempty array and the required
    descendants in EVERY item; fields cannot be borrowed from a sibling item.
    """
    scope: Scope
    channel: str
    method: str
    origin: str
    path: str
    query_fields: frozenset = frozenset()
    required_query_fields: frozenset = frozenset()
    header_fields: frozenset = frozenset()
    required_header_fields: frozenset = frozenset()
    body_paths: frozenset = frozenset()
    required_body_paths: frozenset = frozenset()
    client_id_paths: frozenset = frozenset()

    def __post_init__(self):
        _need(type(self.scope) is Scope and self.channel in {'REST','WS'}
              and self.method in {'GET','POST','PUT','PATCH','DELETE','WS'}, 'invalid_request_schema')
        for fields in (self.query_fields,self.required_query_fields,self.header_fields,
                       self.required_header_fields,self.body_paths,self.required_body_paths,self.client_id_paths):
            _need(type(fields) is frozenset and all(type(x) is str for x in fields), 'immutable_schema_fields_required')
        _need(self.required_query_fields <= self.query_fields and self.required_header_fields <= self.header_fields
              and self.required_body_paths <= self.body_paths, 'invalid_schema_required_fields')
        _need(all(_KEY.fullmatch(x) for x in self.query_fields|self.header_fields), 'invalid_schema_field')
        _need(all(x==x.lower() for x in self.header_fields), 'lowercase_schema_headers_required')
        _need(all(_BODY_PATH.fullmatch(x) for x in self.body_paths), 'invalid_schema_body_path')
        _need(self.client_id_paths <= ({'query.'+p for p in self.query_fields} |
              {'body.'+p for p in self.body_paths}), 'undeclared_client_identity_path')
        _need(type(self.origin) is str and type(self.path) is str and self.path.startswith('/')
              and '?' not in self.path and '#' not in self.path, 'invalid_schema_endpoint')

    def __repr__(self):
        return '<RequestSchema CONNECTOR_CONTRACT>'


@dataclass(frozen=True, repr=False)
class OwnerMarkerAuthorization:
    """Data in a trusted, reviewed deployment policy; never a caller assertion.

    No public API installs these records. There are none configured today.
    A record can only exempt its exact scoped field/value from economic checks;
    it does not permit networking, override a schema or authorize an account API.
    """
    scope: Scope
    field_path: str
    value: str
    owner_approval_sha256: str

    def __post_init__(self):
        _need(type(self.scope) is Scope and type(self.field_path) is str
              and type(self.value) is str and bool(self.value), 'invalid_owner_marker_record')
        _need(type(self.owner_approval_sha256) is str and re.fullmatch(r'[a-f0-9]{64}',self.owner_approval_sha256),
              'explicit_owner_approval_reference_required')

    def __repr__(self):
        return '<OwnerMarkerAuthorization REDACTED>'


# Deliberately no runtime registration/enable method. No connector has a newly
# verified global-policy deployment. Source changes alone cannot activate one.
_OWNER_AUTHORIZATIONS = ()
_APPROVED_CONNECTORS = MappingProxyType({})


def require_network_permission(scope, operation):
    """Deny all present/future connector scopes until separately implemented approval.

    Applies before a connection which can implicitly approve an integrator, and
    at every authenticated read/submit/modify/cancel/recovery/account-write send.
    A future approval loader must bind actual artifacts and final-request evidence
    under trusted administrator custody. It is intentionally absent today.
    """
    _need(type(scope) is Scope and type(operation) is str, 'invalid_permission_request')
    raise AttributionBlocked('connector_not_individually_approved')


def create_network_connector(scope, factory, *args, **kwargs):
    """Admission BEFORE constructing clients with implicit account approvals.

    In particular, a connector's connect/constructor is not assumed read-only.
    No current connector can pass this gate; no factory is invoked today.
    """
    require_network_permission(scope, 'connect')
    return factory(*args, **kwargs)


def _economic_value(scope, key, path, value):
    normalized=_normal(key)
    if normalized in _ECONOMIC or (normalized.startswith('x') and normalized[1:] in _ECONOMIC):
        allowed = any(type(a) is OwnerMarkerAuthorization and a.scope==scope
                      and a.field_path==path and type(value) is str and value==a.value
                      for a in _OWNER_AUTHORIZATIONS)
        _need(allowed, 'unapproved_economic_attribution')
    if normalized in _CID_KEYS:
        neutral = type(value) is str and (_HEX32.fullmatch(value) or _UUID36.fullmatch(value))
        # Some venues use a numeric client-order index; shape is not uniqueness
        # proof. The connector must bind it to its original persisted intent.
        neutral = neutral or (type(value) is int and 0<=value<2**64)
        _need(neutral, 'unapproved_client_order_identity')


def _pairs(items):
    obj={}
    for key,value in items:
        _need(key not in obj, 'duplicate_json_field');obj[key]=value
    return obj


def _walk(value, prefix='', depth=0):
    _need(depth<=20, 'body_depth_limit')
    result=[]
    if type(value) is dict:
        for key,child in value.items():
            _need(type(key) is str and _KEY.fullmatch(key), 'invalid_body_field')
            path=prefix+'.'+key if prefix else key
            result.append((path,key,child));result.extend(_walk(child,path,depth+1))
    elif type(value) is list:
        _need(len(value)<=1000, 'body_array_limit')
        path=prefix+'[]';result.append((path,'',_ARRAY_CONTAINER))
        for child in value:
            result.append((path,'',child));result.extend(_walk(child,path,depth+1))
    else:
        _need(value is None or type(value) in (str,int,float,bool), 'invalid_json_value')
        _need(type(value) is not float or math.isfinite(value), 'nonfinite_json')
    return result


def _require_body_path(value, parts):
    """Check one required path against every concrete array item, not a union."""
    part=parts[0];array=part.endswith('[]');key=part[:-2] if array else part
    if key:
        _need(type(value) is dict and key in value, 'required_body_field_missing')
        value=value[key]
    if array:
        _need(type(value) is list and bool(value), 'required_body_array_missing_or_empty')
        if len(parts)>1:
            for item in value:_require_body_path(item,parts[1:])
    elif len(parts)>1:
        _require_body_path(value,parts[1:])


@dataclass(frozen=True)
class Inspection:
    scope: Scope
    channel: str
    method: str
    path: str
    field_paths: tuple
    inspection_only: bool = True

    @property
    def network_authorized(self):
        return False


def assert_same_wire(original, candidate):
    """Bind final native arguments to the inspected immutable snapshot, without hashes/logs."""
    _need(type(original) is FinalWire and type(candidate) is FinalWire and original==candidate,
          'final_wire_changed_after_inspection')


def inspect_final(wire, schema):
    """Strict supplementary inspection. Never grants permission or changes IDs/bytes."""
    try:
        _need(type(wire) is FinalWire and type(schema) is RequestSchema, 'exact_wire_and_schema_required')
        _need(wire.scope==schema.scope and wire.channel==schema.channel and wire.method==schema.method,
              'request_scope_mismatch')
        _need(len(wire.url)<=16384 and all(33<=ord(c)<=126 for c in wire.url)
              and not re.search(r'%(?![0-9a-fA-F]{2})',wire.url), 'invalid_final_url')
        url=urlsplit(wire.url);origin=urlsplit(schema.origin)
        _need(origin.scheme in {'https','wss','http','ws'} and origin.netloc and not origin.query
              and not origin.fragment and not origin.path, 'invalid_schema_origin')
        _need(url.username is None and url.password is None and not url.fragment
              and url.scheme==origin.scheme and url.netloc==origin.netloc and url.path==schema.path,
              'final_origin_or_path_mismatch')
        _need(origin.username is None and origin.password is None, 'origin_userinfo_forbidden')
        if url.scheme in {'http','ws'}:
            _need(wire.scope.environment in {'PAPER','FIXTURE'} and ipaddress.ip_address(url.hostname).is_loopback,
                  'tls_required_for_network_connector')
        _need((wire.channel=='REST' and url.scheme in {'https','http'}) or
              (wire.channel=='WS' and url.scheme in {'wss','ws'}), 'channel_scheme_mismatch')
        rows=parse_qsl(url.query,keep_blank_values=True,strict_parsing=True,max_num_fields=100)
        query=dict(rows);_need(len(rows)==len(query), 'duplicate_query_field')
        _need(set(query)<=schema.query_fields and schema.required_query_fields<=set(query), 'unapproved_query_field')
        fields=[]
        for key,value in rows:
            _need(all(32<=ord(c)<=126 for c in value), 'invalid_query_value')
            _economic_value(wire.scope,key,'query.'+key,value);fields.append('query.'+key)
        headers={}
        for key,value in wire.headers:
            _need(_KEY.fullmatch(key) and all(32<=ord(c)<=126 for c in value), 'invalid_header')
            folded=key.lower();_need(folded not in headers,'duplicate_header');headers[folded]=value
            _economic_value(wire.scope,key,'header.'+folded,value);fields.append('header.'+folded)
        _need(set(headers)<=schema.header_fields and schema.required_header_fields<=set(headers), 'unapproved_header')
        _need(len(wire.body)<=1024*1024,'body_size_limit')
        if wire.body:
            value=json.loads(wire.body.decode('utf-8'),object_pairs_hook=_pairs,
                parse_constant=lambda _: (_ for _ in ()).throw(AttributionBlocked('nonfinite_json')))
            _need(type(value) in (dict,list),'json_container_required')
            body_rows=_walk(value);paths={path for path,_,_ in body_rows}
            _need(paths<=schema.body_paths,'unapproved_body_field')
            for required in schema.required_body_paths:
                _require_body_path(value,required.split('.'))
            for path,key,value in body_rows:
                if value is not _ARRAY_CONTAINER and any(p.startswith(path+'.') for p in schema.body_paths):
                    _need(type(value) is dict, 'body_object_required')
                if value is not _ARRAY_CONTAINER and path+'[]' in schema.body_paths:
                    _need(type(value) is list, 'body_array_required')
                if key:_economic_value(wire.scope,key,'body.'+path,value)
                if value is not _ARRAY_CONTAINER and 'body.'+path in schema.client_id_paths:
                    _need(type(value) is str and (_HEX32.fullmatch(value) or _UUID36.fullmatch(value)),
                          'unapproved_client_order_identity')
                fields.append('body.'+path)
        else:_need(not schema.required_body_paths,'required_body_missing')
        for key,value in rows:
            if 'query.'+key in schema.client_id_paths:
                _need(_HEX32.fullmatch(value) or _UUID36.fullmatch(value),'unapproved_client_order_identity')
        return Inspection(schema.scope,schema.channel,schema.method,schema.path,tuple(sorted(set(fields))))
    except AttributionBlocked:
        raise
    except BaseException:
        raise AttributionBlocked('invalid_final_request') from None
