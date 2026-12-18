"""Authenticated background runner; job inputs and outputs use the existing R2 store."""
import hashlib,hmac,io,json,os,re,sys,tempfile,urllib.request
from datetime import datetime,timezone
from pathlib import Path
from airport_maps import fetch_geometry,render,encoded,sha,VARIANTS,PALETTES
from airport_diagrams import analyze,approved_geometry,prepare_overlay,surveyed_runways,FAA_RUNWAY_SOURCE,MAX_DOCUMENT
from publisher import R2

def put(store,key,data,content='application/json'):
 if not re.fullmatch('airport-maps/[a-zA-Z0-9_./-]+',key) or '..' in key:raise ValueError('Invalid map object path')
 stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ');day=stamp[:8];scope=day+'/auto/s3/aws4_request';digest=sha(data);path='/'+store.bucket+'/'+key
 names='host;x-amz-content-sha256;x-amz-date';headers=f'host:{store.host}\nx-amz-content-sha256:{digest}\nx-amz-date:{stamp}\n'
 canonical='PUT\n'+path+'\n\n'+headers+'\n'+names+'\n'+digest;string='AWS4-HMAC-SHA256\n'+stamp+'\n'+scope+'\n'+sha(canonical.encode());secret=('AWS4'+os.environ['R2_SECRET_ACCESS_KEY']).encode()
 for part in (day,'auto','s3','aws4_request'):secret=hmac.new(secret,part.encode(),hashlib.sha256).digest()
 signature=hmac.new(secret,string.encode(),hashlib.sha256).hexdigest();authorization=f"AWS4-HMAC-SHA256 Credential={os.environ['R2_ACCESS_KEY_ID']}/{scope}, SignedHeaders={names}, Signature={signature}"
 request=urllib.request.Request('https://'+store.host+path,method='PUT',data=data,headers={'Authorization':authorization,'x-amz-date':stamp,'x-amz-content-sha256':digest,'Content-Type':content})
 with urllib.request.urlopen(request,timeout=90) as response:
  if response.status not in (200,201):raise ValueError('Airport map storage failed')
def run(store,job,work,save):
 if set(job)-{'schema','id','mode','airport','identity','version','options','source','created_at','reference'} or job.get('schema')!=1 or job.get('mode') not in ('fetch','render','analyze','build','overlay'):raise ValueError('Invalid map job')
 airport=job['airport'];icao=airport['icao'];id=job['id']
 if not re.fullmatch('[A-Z0-9]{4}',icao) or not re.fullmatch('[a-f0-9-]{36}',id):raise ValueError('Invalid map job identity')
 prefix='airport-maps/jobs/'+id+'/'
 def asset(raw,extension):
  key=prefix+sha(raw)+extension;save(key,raw,'image/png' if extension=='.png' else 'application/json');return dict(key=key,sha256=sha(raw),bytes=len(raw))
 progress=lambda message:save(prefix+'progress.json',encoded(dict(message=message)),'application/json')
 options=job.get('options',{})
 if set(options)-{'bounds','padding','density','optional','osm_id','viewport','master','design','layers','runway_labels','include_reference'}:raise ValueError('Invalid map options')
 source=job.get('source') or {};geo=None
 if job['mode'] in ('fetch','build'):
  progress('Retrieving airport perimeter and OSM infrastructure')
  bounds=options.get('bounds')
  raw,geo=fetch_geometry(airport,bbox=bounds,osm_id=options.get('osm_id'))
  if job['mode']=='build' and not geo['counts'].get('runway'):
   raise ValueError('No runway geometry found in the OSM airport extent')
  raw_source=asset(encoded(raw),'.json');geometry=asset(encoded(geo),'.geojson')
  fetched_source=dict(schema=1,id=id,mode='fetch',identity=job['identity'],source=raw_source,geometry=geometry,counts=geo['counts'],warnings=geo['warnings'],bounds=geo['bounds'],retrieved_at=geo['retrieved_at'],source_timestamp=geo['source_timestamp'],lookup=dict(bounds=bounds,osm_id=options.get('osm_id')))
  if job['mode']=='fetch':return fetched_source
  source=fetched_source
 ref=source.get('geometry')
 if ref and geo is None:
  if not re.fullmatch(r'airport-maps/jobs/[a-f0-9-]{36}/[a-f0-9]{64}\.geojson',ref['key']) or not 0<ref['bytes']<=24*1024**2:raise ValueError('Invalid geometry reference')
  path=work/'geometry.geojson';store.get(ref['key'],path,ref['sha256'],ref['bytes']);geo=json.loads(path.read_bytes())
  if geo['airport_icao']!=icao:raise ValueError('Source airport mismatch')
 reference=job.get('reference')
 if job['mode'] in ('analyze','overlay'):
  progress('Aligning the airport diagram' if job['mode']=='overlay' else 'Extracting and comparing reference diagram geometry')
  if not reference or reference.get('format') not in ('pdf','png','jpeg'):raise ValueError('Invalid diagram format')
  file=reference['file']
  if (not re.fullmatch(r'airport-maps/references/[a-f0-9-]{36}/[a-f0-9]{64}\.(pdf|png|jpeg)',file['key'])
      or not 0<file['bytes']<=MAX_DOCUMENT):raise ValueError('Invalid diagram reference')
  path=work/'diagram';store.get(file['key'],path,file['sha256'],file['bytes'])
  if job['mode']=='overlay':
   controls=reference['controls'];runways=[]
   if not controls:
    request=urllib.request.Request(FAA_RUNWAY_SOURCE,headers={'User-Agent':'PlaneSlate-AirportDiagram/1.0'})
    limit=24*1024**2
    with urllib.request.urlopen(request,timeout=40) as response:archive=response.read(limit+1)
    if len(archive)>limit:raise ValueError('FAA runway source exceeds download limit')
    runways=surveyed_runways(icao,io.BytesIO(archive))
   png,meta,fit=prepare_overlay(path.read_bytes(),airport,runways,controls)
   payload=asset(png,'.png')
   details=dict(**meta,airport_icao=icao,style='diagram_overlay',projection='EPSG:3857',
      rotation_deg=0,asset_version=job['version'],sha256=payload['sha256'],bytes=payload['bytes'])
   return dict(schema=1,id=id,mode='overlay',kind='overlay',identity=job['identity'],version=job['version'],
      reference_token=reference['token'],reference_id=reference['id'],alignment=fit,
      assets=[dict(**payload,metadata=dict(**details,variant=variant)) for variant in ('mini','plus')])
  png,report=analyze(path.read_bytes(),reference['format'],reference['page'],geo,reference['controls'])
  return dict(schema=1,id=id,mode='analyze',identity=job['identity'],reference_id=reference['id'],
      osm_sha=ref['sha256'] if ref else None,page=report['page'],pages=report['pages'],
      report=asset(encoded(report),'.json'),preview=asset(png,'.png'))
 if geo is None:raise ValueError('Fetch OSM geometry before rendering')
 reference_token=None;combined_source=None
 if options.get('include_reference'):
  if not reference or reference['analysis']['osm_sha']!=ref['sha256']:raise ValueError('Analyze the diagram against the current OSM source first')
  report=reference['analysis']['report']
  if not re.fullmatch(r'airport-maps/jobs/[a-f0-9-]{36}/[a-f0-9]{64}\.json',report['key']) or not 0<report['bytes']<=4*1024**2:raise ValueError('Invalid analysis reference')
  path=work/'diagram-analysis.json';store.get(report['key'],path,report['sha256'],report['bytes'])
  geo=approved_geometry(geo,json.loads(path.read_bytes()),reference['approved'],reference)
  combined_source=asset(encoded(geo),'.geojson')
  source={**source,'geometry':combined_source}
  reference_token=reference['token']
 assets=[];variants=dict(VARIANTS)
 if options.get('master'):variants['master']=(2048,2048)
 viewport=options.get('viewport')
 if viewport:
  if not isinstance(viewport,list) or len(viewport)!=2 or any(type(v)is not int or not 256<=v<=2048 for v in viewport):raise ValueError('Invalid Plus viewport')
  variants['plus']=tuple(viewport)
 for variant,size in variants.items():
  for style in PALETTES:
   progress('Rendering '+variant+' / '+style)
   png,meta=render(geo,variant,style,size=size,padding=options.get('padding',.08),density=options.get('density','none'),optional=options.get('optional',True),bbox=options.get('bounds'),version=job['version'],design=options.get('design','diagram'),layers=options.get('layers'),runway_labels=options.get('runway_labels',False))
   assets.append(dict(**asset(png,'.png'),metadata=meta))
 warnings=list(dict.fromkeys(warning for ref in assets for warning in ref['metadata']['warnings']))
 return dict(schema=1,id=id,mode=job['mode'],identity=job['identity'],version=job['version'],assets=assets,source=source,options=options,counts=geo['counts'],warnings=warnings,bounds=geo['bounds'],generated_at=datetime.now(timezone.utc).isoformat(),reference_token=reference_token,combined_source=combined_source)
def main():
 id=os.environ['JOB_ID'];checksum=os.environ['SNAPSHOT_SHA256'];key=os.environ['SNAPSHOT_KEY']
 if not re.fullmatch('[a-f0-9-]{36}',id) or key!='airport-maps/jobs/'+id+'/input.json':raise ValueError('Invalid job input')
 store=R2()
 with tempfile.TemporaryDirectory() as directory:
  work=Path(directory);path=work/'input.json';store.get(key,path,checksum,65536);job=json.loads(path.read_bytes())
  if job['id']!=id:raise ValueError('Job mismatch')
  # Existing publisher credentials remain read-only. The authenticated Admin
  # imports this job-scoped build artifact using its own R2 binding.
  output=Path('airport-map-output');output.mkdir(exist_ok=True)
  def save(key,raw,content='application/json'):
   prefix='airport-maps/jobs/'+id+'/'
   if not key.startswith(prefix) or not re.fullmatch(r'[a-zA-Z0-9_.-]+',key[len(prefix):]):raise ValueError('Invalid map output')
   (output/key[len(prefix):]).write_bytes(raw)
  try:result=run(store,job,work,save)
  except Exception as error:
   save('airport-maps/jobs/'+id+'/result.json',encoded(dict(schema=1,id=id,error=str(error)[:240])))
   raise
  save('airport-maps/jobs/'+id+'/result.json',encoded(result))
if __name__=='__main__':main()
