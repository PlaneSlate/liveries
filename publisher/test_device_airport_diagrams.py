"""Device releases omit old diagram payloads while retaining airport facts and logos."""
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile
from copy import deepcopy

from PIL import Image
from airport_catalog import check
from catalog_package import AIRCRAFT_FIELDS, encoded, sha, write_package
from content_release import prepare, verify
from sd_manager import ContentPackage, Package
from content_publisher import publish_sd_downloads


class LocalGitHub:
    """Exercise the complete SD release stage without any external publication."""
    def __init__(self):
        self.release=None;self.uploads={};self.activations=0
    def request(self,method,path,data=None):
        if method=='GET':
            return [] if path.startswith('/releases?') else deepcopy(self.release)
        if method=='POST':
            self.release=dict(id=1,assets=[],**data)
        elif method=='PATCH':
            self.release.update(data);self.activations+=1
        else:raise AssertionError(method)
        return deepcopy(self.release)
    def upload(self,release_id,path):
        assert release_id==1
        raw=path.read_bytes();self.uploads[path.name]=raw
        self.release['assets'].append(dict(name=path.name,state='uploaded',size=len(raw),digest='sha256:'+sha(raw)))


class DeviceAirportDiagramsTests(unittest.TestCase):
    def test_all_three_products_exclude_diagrams_without_changing_capture(self):
        def png(color):
            out=io.BytesIO();Image.new('RGBA',(16,16),color).save(out,format='PNG');return out.getvalue()
        logo=png((20,100,220,255));diagram=png((240,10,20,255));digest=sha(logo)
        aircraft=dict.fromkeys(AIRCRAFT_FIELDS,'');aircraft.update(icao='A320',planeslate_name='A320ceo',livery_name='A320ceo')
        airport=dict(id='oa:1',name='Zürich Airport',city='Zurich',country='CH',country_name='Switzerland',
            icao='LSZH',iata='ZRH',latitude=47.458056,longitude=8.548056,elevation_m=432,type='large_airport',
            passengers=None,passengers_year=None,runways=[],logo=dict(key='admin/airports/logos/1/'+digest+'.png',sha256=digest))
        entries=[]
        for variant in ('mini','plus'):
            metadata=dict(airport_icao='LSZH',variant=variant,style='diagram_overlay',projection='EPSG:3857',width=16,height=16,
                rotation_deg=0,asset_version=1,sha256=sha(diagram),bytes=len(diagram),rendering_bounds=dict(min_x=951000,min_y=6010000,max_x=957000,max_y=6014500))
            entries.append(dict(metadata=metadata,key='airport-maps/jobs/12345678-1234-4123-8123-123456789abc/'+sha(diagram)+'.png',sha256=sha(diagram),bytes=len(diagram)))
        airport['maps']=dict(kind='overlay',version=1,assets=entries,provenance=dict(source='Test diagram',license='Test license'))
        snapshot=dict(schema=1,component='catalog',revision=1,assets_revision=1,assets_sequence=0,
            aircraft=[aircraft],airlines=[dict(id='SWR',icao='SWR',iata='LX',airline_name='Swiss',registered_in='Switzerland')],
            aliases=[],registrations=[],airports=[airport])
        captured=encoded(snapshot)
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);library=root/'library.zip';prefix='library/generations/images-1/';image_path=prefix+digest+'.png'
            index=b''.join(encoded(dict(type='A320',airline='SWR',layout=layout,source_filename='A320ceo_HB-AZA.png',path=image_path,bytes=len(logo),sha256=digest,width=16,height=16))+b'\n' for layout in ('compact','large'))
            index_path=prefix+'index.jsonl';manifest=dict(schema=1,version='images-1',mapping_version='v1',index=dict(path=index_path,bytes=len(index),sha256=sha(index),entries=2))
            write_package({image_path:logo,index_path:index,'library/manifest.json':encoded(manifest)},library)
            output=root/'release'
            # No diagram images/sources supplied: release must not try to load them.
            receipt=prepare(snapshot,{p:library for p in ('micro_360','mini_800')},output,'1.0.43',43,
                repository='PlaneSlate/liveries',airport_logos={digest:logo},airport_map_baselines={'1.0.42':{'LSZH':sha(encoded(airport['maps']))}})
            verify(output)
            self.assertEqual(encoded(snapshot),captured);self.assertEqual(receipt['catalog_snapshot_sha256'],sha(captured))
            self.assertNotIn('airport_map_catalogs',receipt);self.assertFalse(list(output.glob('airport-maps-source-*.zip')))
            self.assertEqual(json.loads((output/'airport-map-inventory.json').read_bytes())['airports'],{})
            for product in ('micro_360','mini_800','plus_1280'):
                content=ContentPackage(output/(product+'-content-1.0.43.psu'))
                try:
                    self.assertNotIn('airport_variant',content.header)
                    catalog=Package(Path(content.temporary.name)/'catalog.zip')
                    try:
                        meta=catalog.manifest['airports'];raw=catalog.read(meta['path'],64*1024**2);row=check(raw)[0]
                        self.assertNotIn('maps',row);self.assertEqual(row['icao'],'LSZH');self.assertIn(logo,raw);self.assertNotIn(diagram,raw)
                    finally:catalog.close()
                finally:content.close()
            github=LocalGitHub()
            publish_sd_downloads(output,'1.0.43',github)
            self.assertFalse(github.release['draft']);self.assertEqual(github.activations,1)
            self.assertEqual(set(github.uploads),{'SHA256SUMS.txt',*[p+'-sd-card-1.0.43.zip' for p in ('micro_360','mini_800','plus_1280')]})
            for product in ('micro_360','mini_800','plus_1280'):
                with zipfile.ZipFile(io.BytesIO(github.uploads[product+'-sd-card-1.0.43.zip'])) as archive:
                    self.assertIsNone(archive.testzip());self.assertIn('usb-content.a',archive.namelist())
                    manifest=json.loads(archive.read('catalog/manifest.json'))
                    raw=archive.read(manifest['airports']['path']);self.assertNotIn('maps',check(raw)[0])
                    self.assertIn(logo,raw);self.assertNotIn(diagram,raw)
            # Existing verified SD releases remain immutable and safe to retry.
            first=deepcopy(github.uploads);publish_sd_downloads(output,'1.0.43',github)
            self.assertEqual(github.uploads,first);self.assertEqual(github.activations,1)


if __name__=='__main__':unittest.main()
