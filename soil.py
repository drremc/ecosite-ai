"""USDA-NRCS SSURGO screening for EcoSite v13.

Uses official USDA SSURGO polygon map units (ArcGIS FeatureServer) and
Soil Data Access tabular components/horizons. None of these readings are field
measurements. A soil map unit contains component variation and surface disturbance
can make mapped values unsuitable for planting. Never silently manufacture data.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
import re

import requests
from shapely.geometry import shape
from shapely.ops import unary_union
from model import acres_of, ensure_polygon

POLYGONS_URL = 'https://apps.geo.fpac.usda.gov/nrcs-geodata/rest/services/soils/cg_soils/FeatureServer/0/query'
SDA_URL = 'https://sdmdataaccess.sc.egov.usda.gov/Tabular/post.rest'
WMS_URL = 'https://sdmdataaccess.sc.egov.usda.gov/Spatial/SDM.wms'
USDA_HELP = 'https://sdmdataaccess.sc.egov.usda.gov/webservicehelp.aspx'
USDA_MAP = 'https://websoilsurvey.nrcs.usda.gov/'
SOIL_SOURCE = 'USDA NRCS SSURGO / Soil Data Access'
MAX_MAP_UNITS = 35


def _check_json(response):
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get('error'):
        raise ValueError('USDA service returned an error or an invalid response.')
    return payload


def _as_float(value):
    try:
        return float(value) if value not in (None, '', 'NULL') else None
    except (ValueError, TypeError):
        return None


def _str(value):
    return str(value).strip() if value is not None else ''


def _sda_rows(response):
    obj = _check_json(response)
    table = obj.get('Table') or []
    if not table:
        return []
    headers = [str(x).lower() for x in table[0]]
    if not {'mukey', 'cokey'}.issubset(headers):
        raise ValueError('USDA soil attribute response has unexpected columns.')
    # JSON+COLUMNNAME may include an additional column-type row.
    data = table[1:]
    if data and len(data[0]) == len(headers) and all(_str(v).lower() in
        {'string','int','integer','long','double','float','decimal','smallint',
         'datetime','boolean','bit','numeric','real'} for v in data[0]):
        data = data[1:]
    return [dict(zip(headers, row)) for row in data if isinstance(row, list) and len(row) == len(headers)]


def _query_map_units(area, session):
    bounds = area.bounds
    geometry = {'xmin':bounds[0], 'ymin':bounds[1], 'xmax':bounds[2], 'ymax':bounds[3],
                'spatialReference':{'wkid':4326}}
    response = session.post(POLYGONS_URL, data={
        'f':'geojson','where':'1=1','geometry':json.dumps(geometry),
        'geometryType':'esriGeometryEnvelope','inSR':'4326',
        'spatialRel':'esriSpatialRelIntersects',
        'outFields':'mukey,muname,musym,areasymbol','returnGeometry':'true',
        'outSR':'4326','resultRecordCount':'1000',
    },timeout=24,headers={'User-Agent':'EcoSite-AI-educational-prototype/1.3'})
    obj = _check_json(response)
    if obj.get('exceededTransferLimit') or len(obj.get('features', [])) >= 1000:
        raise ValueError('Too many soil map polygons for this screen. Select a smaller rectangle.')
    groups = {}
    for item in obj.get('features', []):
        attrs = item.get('properties') or item.get('attributes') or {}
        attrs = {str(k).lower():v for k,v in attrs.items()}
        key = _str(attrs.get('mukey'))
        if not key.isdigit() or not item.get('geometry'):
            continue
        try:
            intersect = shape(item['geometry']).intersection(area)
            if intersect.is_empty:
                continue
            affected = acres_of(intersect)
        except (ValueError,TypeError):
            continue
        if affected <= 0:
            continue
        if key not in groups:
            groups[key]={'mukey':key,'name':_str(attrs.get('muname')) or 'Unnamed map unit',
                         'symbol':_str(attrs.get('musym')),'acres':0.0,'shapes':[]}
        groups[key]['shapes'].append(intersect)
    if len(groups)>MAX_MAP_UNITS:
        raise ValueError('This area includes too many different mapped soil units. Try a smaller area.')
    for item in groups.values():
        item['geometry'] = unary_union(item.pop('shapes'))
        item['acres'] = acres_of(item['geometry'])
    return sorted(groups.values(),key=lambda x:-x['acres'])


def _query_attributes(mukeys, session):
    if not mukeys:
        return []
    # MUKEY from USDA and checked digits only; no user-provided SQL fragments.
    if len(mukeys)>MAX_MAP_UNITS or any(not re.fullmatch(r'\d{1,14}', key) for key in mukeys):
        raise ValueError('Unexpected soil map-unit keys.')
    keys=','.join("'"+key+"'" for key in mukeys)
    # The dominant component describes a *typical* soil in the map unit,
    # not a measured condition at any given location.
    sql=("SELECT TOP 2000 c.mukey, c.cokey, c.compname, c.comppct_r, "
         "c.drainagecl, c.hydricrating, h.hzdept_r, h.hzdepb_r, "
         "h.ph1to1h2o_r, h.sandtotal_r, h.silttotal_r, h.claytotal_r, "
         "h.awc_r, tg.texdesc "
         "FROM component c "
         "LEFT OUTER JOIN chorizon h ON c.cokey = h.cokey "
         "LEFT OUTER JOIN chtexturegrp tg ON h.chkey = tg.chkey AND tg.rvindicator = 'Yes' "
         f"WHERE c.mukey IN ({keys}) "
         "ORDER BY c.mukey, c.comppct_r DESC, h.hzdept_r")
    response=session.post(SDA_URL,data={'query':sql,'format':'JSON+COLUMNNAME'},
        timeout=32,headers={'User-Agent':'EcoSite-AI-educational-prototype/1.3'})
    return _sda_rows(response)


def _surface_summary(rows, mukey):
    rows = [r for r in rows if _str(r.get('mukey')) == str(mukey)]
    if not rows:
        return {'component':None,'component_pct':None,'drainage':None,'hydric':None,
                'texture':None,'ph':None,'awc':None,'moisture':'unknown',
                'notes':['USDA did not provide component details for this soil map unit.']}
    by_component=defaultdict(list)
    for r in rows:
        by_component[_str(r.get('cokey'))].append(r)
    ranked=sorted(by_component.values(),
        key=lambda group:(_as_float(group[0].get('comppct_r')) or 0),reverse=True)
    component=ranked[0]
    first=component[0]
    surface=[]
    for r in component:
        top=_as_float(r.get('hzdept_r')); bottom=_as_float(r.get('hzdepb_r'))
        if top is None or bottom is None:
            continue
        thickness=max(0.0,min(bottom,30.0)-max(top,0.0))
        if thickness>0:
            surface.append((top,thickness,r))
    surface.sort(key=lambda pair:pair[0])
    def weighted(col):
        vals=[(_as_float(r.get(col)),weight) for _top,weight,r in surface]
        vals=[(v,w) for v,w in vals if v is not None]
        return round(sum(v*w for v,w in vals)/sum(w for v,w in vals),2) if vals else None
    texture = next((_str(r.get('texdesc')) for _top,w,r in surface
                    if _str(r.get('texdesc'))),None)
    drainage=_str(first.get('drainagecl')) or None
    hydric=_str(first.get('hydricrating')) or None
    notes=[]
    moisture=moisture_from_drainage(drainage, hydric)
    if moisture=='unknown':
        notes.append('USDA drainage information is missing or not decisive; choose moisture manually.')
    pct=_as_float(first.get('comppct_r'))
    if pct is not None and pct < 50:
        notes.append('The largest mapped component represents less than half this map unit; soil variation may be substantial.')
    if not surface:
        notes.append('No 0–30 cm soil-horizon estimates were available.')
    return {'component':_str(first.get('compname')) or None,'component_pct':pct,
            'drainage':drainage,'hydric':hydric,'texture':texture,
            'ph':weighted('ph1to1h2o_r'),'awc':weighted('awc_r'),
            'sand':weighted('sandtotal_r'), 'silt':weighted('silttotal_r'),
            'clay':weighted('claytotal_r'), 'moisture':moisture,'notes':notes}


def moisture_from_drainage(drainage, hydric=None):
    """Conservative planting moisture *tendency*, not a field moisture measurement."""
    d=(drainage or '').lower()
    if 'very poorly' in d or 'somewhat poorly' in d or 'poorly' in d:
        return 'wet'
    if 'excessively drained' in d:
        return 'dry'
    if 'well drained' in d or 'moderately well' in d:
        return 'average'
    return 'unknown'


def analyze_soil(feature, *, session=None):
    """Survey-based soil screening for drawn restoration footprint.

    Return status='unavailable' with an honest reason on network/data failure.
    Raise for invalid user geometry; never silently mark unavailable as dry.
    """
    area=ensure_polygon(feature)
    session=session or requests
    total=acres_of(area)
    result={'status':'unavailable','source':SOIL_SOURCE,'soil_units':[],
            'area_acres':round(total,2), 'coverage_pct':0.0,'dominant':None,
            'moisture_estimate':'unknown', 'warnings':[],
            'checked_utc':datetime.now(timezone.utc).isoformat(),
            'links':{'soil_data_access':USDA_HELP,'web_soil_survey':USDA_MAP}}
    try:
        units=_query_map_units(area,session)
    except Exception:
        result['warnings'].append('USDA soil-map polygons could not be retrieved. Please try again later or choose moisture manually.')
        return result
    if not units:
        result['warnings'].append('No USDA SSURGO soil-map units were returned for this area. Do not assume dry or average soil.')
        return result
    # Areas can overlap slightly at survey seams; cap coverage and report the
    # polygon fractions as approximations rather than exact land measurements.
    covered=min(total,sum(u['acres'] for u in units))
    result['coverage_pct']=round(100*covered/total,1)
    try:
        attributes=_query_attributes([u['mukey'] for u in units],session)
    except Exception:
        attributes=[]
        result['warnings'].append('USDA map units were found, but soil properties could not be retrieved. Retry or select site conditions manually.')
    for u in units:
        props=_surface_summary(attributes,u['mukey'])
        result['soil_units'].append({**{k:v for k,v in u.items() if k!='geometry'},
                                     'share_pct':round(100*u['acres']/total,1),
                                     **props})
    major=result['soil_units'][0]
    result['dominant']=major
    result['status']='available' if attributes and major['drainage'] else 'partial'
    if (major['share_pct'] >= 70 and result['coverage_pct'] >= 70 and
            (major.get('component_pct') or 0) >= 50):
        result['moisture_estimate']=major['moisture']
    else:
        result['warnings'].append('Multiple soil map units or mixed soil components occur here. Review the soils separately rather than assuming uniform moisture.')
    if result['coverage_pct']<95:
        result['warnings'].append('USDA polygons do not cover the full selected area; unmapped portions remain unknown.')
    if any(u['hydric'] and u['hydric'].lower() in ('yes','all') for u in result['soil_units']):
        result['warnings'].append('A mapped soil component has a hydric-soil rating. This is not a wetland delineation; check restrictions before disturbing the site.')
    result['warnings'].append('SSURGO describes soil-map units and typical components, not measured soil at this parcel. Fill, compaction, drainage modification, and contamination may change planting conditions.')
    return result


def soil_geojson(feature, *, session=None):
    """Return clipped soil polygons for optional layer; no map geometry is invented."""
    area=ensure_polygon(feature)
    units=_query_map_units(area,session or requests)
    return {'type':'FeatureCollection','features':[
        {'type':'Feature','geometry':u['geometry'].__geo_interface__,
         'properties':{'mukey':u['mukey'],'name':u['name'],'symbol':u['symbol']}}
        for u in units]}
