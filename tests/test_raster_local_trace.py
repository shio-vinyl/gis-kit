from pathlib import Path
import sys
import tempfile
import unittest
import importlib.util
import json

SCRIPTS=Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0,str(SCRIPTS))
spec=importlib.util.spec_from_file_location('local_trace',SCRIPTS/'raster-local-trace.py')
T=importlib.util.module_from_spec(spec);spec.loader.exec_module(T)
import numpy as np
from PIL import Image,ImageDraw


class Trace(unittest.TestCase):
    def test_paths_cover_graph_edges_once(self):
        mask=np.zeros((20,20),bool)
        mask[3:15,7]=True;mask[8,3:15]=True
        g=T.graph(mask);p=T.paths(g)
        expected={tuple(sorted((a,b))) for a,bs in g.items() for b in bs}
        actual=[tuple(sorted((a,b))) for line in p for a,b in zip(line,line[1:])]
        self.assertEqual(set(actual),expected);self.assertEqual(len(actual),len(expected))

    def test_closed_loop_and_corner_shortcuts(self):
        mask=np.zeros((12,12),bool)
        mask[2,2:9]=True;mask[8,2:9]=True;mask[2:9,2]=True;mask[2:9,8]=True
        result=T.paths(T.graph(mask))
        self.assertEqual(len(result),1);self.assertEqual(result[0][0],result[0][-1])

    def test_route_refuses_bridge_and_ambiguous_seed(self):
        mask=np.zeros((10,10),bool);mask[2,1:8]=True;mask[6,1:8]=True
        g=T.graph(mask)
        with self.assertRaisesRegex(ValueError,'disconnected'):T.route(g,[1,2],[1,6],0)
        with self.assertRaisesRegex(ValueError,'Ambiguous'):T.route(g,[1,4],[7,2],3)
        line,info=T.route(g,[1,2],[7,2],0)
        self.assertEqual(len(line),7);self.assertEqual(info['start_distance'],0)

    def test_two_shores_pixel_origin_and_preservation(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);image=root/'map.png';im=Image.new('RGB',(120,100),'white');draw=ImageDraw.Draw(im)
            draw.line([(30,30),(30,65)],fill='black',width=1)
            draw.line([(35,30),(35,65)],fill='black',width=1)
            im.save(image);raw=image.read_bytes()
            result=T.run(image,root/'output',[20,20,50,80],threshold=128,min_length=0,simplify=0)
            self.assertEqual(result['paths'],2)
            record=json.loads((root/'output/candidates.json').read_text(encoding='utf-8'))
            xs={p[0] for item in record['paths'] for p in item['geometry']['coordinates']}
            self.assertEqual(xs,{30,35});self.assertEqual(image.read_bytes(),raw)
            self.assertTrue((root/'output/labels-3x.png').exists())
            with self.assertRaises(ValueError):T.run(image,root/'bad',[20,20,50,80],start=[float('nan'),20],end=[30,40])

if __name__=='__main__':unittest.main()


def candidate(directory):
    record = json.loads((directory / 'candidates.json').read_text(encoding='utf-8'))
    path, = record['paths']
    assert path['status'] == 'program_trace_candidate'
    return record, T.LineString(path['geometry']['coordinates'])


def test_crossing_and_nearby_shore_with_short_ink_gap(tmp_path):
    image = tmp_path / 'banks.png'
    im = Image.new('L', (220, 130), 240)
    draw = ImageDraw.Draw(im)
    draw.line([(15, 60), (202, 60)], fill=45, width=3)
    draw.line([(15, 69), (202, 69)], fill=33, width=3)
    draw.rectangle((100, 57, 104, 62), fill=240)
    draw.line([(55, 38), (91, 69), (160, 69), (179, 58), (192, 45)], fill=25, width=3)
    draw.line([(82, 27), (131, 98)], fill=25, width=3)
    im.save(image)
    seeds = {'start': [19, 60], 'end': [198, 60]}
    bounds = [5, 5, 215, 120]
    T.run(image, tmp_path / 'se2', bounds, **seeds)
    T.run(image, tmp_path / 'skeleton', bounds, method='skeleton', **seeds)
    _, new = candidate(tmp_path / 'se2')
    _, old = candidate(tmp_path / 'skeleton')
    expected = T.LineString([seeds['start'], seeds['end']])
    assert new.hausdorff_distance(expected) <= 1
    assert old.hausdorff_distance(expected) >= 8


def test_seeded_path_crosses_text_and_missing_ink(tmp_path):
    import pytest

    image = tmp_path / 'occlusion.png'
    im = Image.new('L', (220, 130), 240)
    draw = ImageDraw.Draw(im)
    draw.line([(20, 65), (200, 65)], fill=55, width=3)
    draw.rectangle((90, 61, 128, 68), fill=240)
    draw.text((76, 54), 'HAMBURG', fill=30)
    draw.line([(83, 33), (125, 96)], fill=25, width=2)
    im.save(image)
    bounds = [0, 0, 220, 130]
    seeds = {'start': [22, 65], 'end': [198, 65]}
    with pytest.raises(ValueError, match='disconnected'):
        T.run(image, tmp_path / 'skeleton', bounds, method='skeleton', **seeds)
    with pytest.raises(ValueError, match='both seeds'):
        T.run(image, tmp_path / 'unseeded', bounds, method='se2')
    T.run(image, tmp_path / 'se2', bounds, **seeds)
    record, line = candidate(tmp_path / 'se2')
    assert record['route']['heading_bins'] == 16
    assert record['threshold'] is None
    assert record['ridge_response_sha256']
    assert line.hausdorff_distance(T.LineString([seeds['start'], seeds['end']])) <= 7


def test_real_scan_stays_on_selected_bank(tmp_path):
    import pytest

    # Unmarked Original panel of the repository's Tan Qixiang atlas example.
    # Independent bank checkpoints in source-pixel coordinates bracket the grid crossing.
    image = SCRIPTS.parent / 'assets/vectorization/local-revision.png'
    bounds = [0, 190, 257, 412]
    seeds = {'start': [10, 362], 'end': [235, 245]}
    expected = T.LineString([(11, 363), (20, 337), (32, 315), (50, 305), (76, 303),
                             (100, 309), (133, 302), (157, 288), (180, 261),
                             (202, 242), (220, 240), (235, 245)])
    with pytest.raises(ValueError, match='Seed too far from skeleton'):
        T.run(image, tmp_path / 'skeleton', bounds, method='skeleton', **seeds)
    T.run(image, tmp_path / 'se2', bounds, **seeds)
    _, line = candidate(tmp_path / 'se2')
    assert line.hausdorff_distance(expected) <= 6
